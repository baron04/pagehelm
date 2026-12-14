"""Yudao convention write provenance, FK/reference resolution, and update semantics tests."""
from __future__ import annotations

import copy
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace as NS
import unittest

from web_operation_agent.business.errors import (
    BusinessMutationRefusedError,
    BusinessToolPermissionError,
    BusinessToolRequestError,
)
from web_operation_agent.schemas import ElementRef
from web_operation_agent.state.identity import OperationContext, PrincipalContext
from web_operation_agent_yudao.writes.convention_writes import YudaoConventionWritePort
from web_operation_agent_yudao.writes.native_submit import _enrich_erp_line_totals
from web_operation_agent_yudao.executor.slim_loop import _unavailable_already_matches
from web_operation_agent_yudao.rules.source import YudaoSource
from web_operation_agent_yudao.writes.writes import native_tools
from web_operation_agent_yudao.tests.convention_write_support import (
    ConventionWriteTestCase,
    FakeGoalData,
    FakeYudaoClient,
    _ctx,
    _synthetic_openapi,
    _write_synthetic_release,
)


class ConventionResolutionTests(ConventionWriteTestCase):
    def test_coupon_fen_update_refuses_unitless_number_and_preserves_other_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = _write_synthetic_release(Path(tmp))
            client = FakeYudaoClient()
            tools = native_tools(client, FakeGoalData(_synthetic_openapi(), source=source))

            # Unitless non-zero number on fen field is refused before any card
            with self.assertRaises(BusinessToolRequestError):
                tools.prepare_mutation(
                    "update_record",
                    {
                        "entity": "promotion/coupon-template",
                        "target": "合成满减券",
                        "changes": [{"field": "使用门槛", "value": 200}],
                    },
                    context=_ctx(),
                )

            # Explicit '200元' scales to 20000 fen and preserves discountPrice/description/status
            inputs = {
                "entity": "promotion/coupon-template",
                "target": "合成满减券",
                "changes": [
                    {"field": "使用门槛", "value": "200元"},
                    {"field": "description", "value": "原说明；补充限新客"},
                ],
            }
            spec = tools.prepare_mutation("update_record", inputs, context=_ctx())
            expected = tools.get("update_record").effect_contract.project_inputs(inputs)
            spec.effect_projection.require(expected)
            res = tools.execute_mutation("update_record", spec.args, context=_ctx())
            spec.effect_projection.require_receipt(res.content)
            self.assertTrue(res.content["verified"])
            self.assertEqual(client.records[("promotion/coupon-template", 7)]["usePrice"], 20000)
            self.assertEqual(client.records[("promotion/coupon-template", 7)]["discountPrice"], 1500)
            self.assertEqual(client.records[("promotion/coupon-template", 7)]["description"], "原说明；补充限新客")
            self.assertEqual(client.records[("promotion/coupon-template", 7)]["status"], 0)

    def test_employee_fk_and_dict_update_and_spu_two_state_toggle(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = _write_synthetic_release(Path(tmp))
            client = FakeYudaoClient()
            tools = native_tools(client, FakeGoalData(_synthetic_openapi(), source=source))

            emp_inputs = {
                "entity": "hrm/employee",
                "target": "周敏",
                "changes": [
                    {"field": "deptId", "value": "总公司/研发中心"},
                    {"field": "员工状态", "value": "正式"},
                ],
            }
            spec = tools.prepare_mutation("update_record", emp_inputs, context=_ctx())
            res = tools.execute_mutation("update_record", spec.args, context=_ctx())
            spec.effect_projection.require_receipt(res.content)
            self.assertTrue(res.content["verified"])
            self.assertEqual(client.records[("hrm/employee", 11)]["deptId"], 102)
            self.assertEqual(client.records[("hrm/employee", 11)]["status"], 1)
            self.assertEqual(client.records[("hrm/employee", 11)]["mobile"], "13800000011")

            # Product SPU two-state toggle: 上架 (1) -> 下架 (0)
            spu_inputs = {"entity": "product/spu", "target": "合成台灯", "status": "下架"}
            spu_spec = tools.prepare_mutation("toggle_record_status", spu_inputs, context=_ctx())
            spu_res = tools.execute_mutation("toggle_record_status", spu_spec.args, context=_ctx())
            spu_spec.effect_projection.require_receipt(spu_res.content)
            self.assertTrue(spu_res.content["verified"])
            self.assertEqual(client.records[("product/spu", 50)]["status"], 0)

            # Product SPU in recycle bin (-1) is refused as outside reversible two-state range
            with self.assertRaises(BusinessToolRequestError):
                tools.prepare_mutation(
                    "toggle_record_status",
                    {"entity": "product/spu", "target": "回收站商品", "status": "上架"},
                    context=_ctx(),
                )

            # Concurrent drift before dispatch is refused
            spu_up = {"entity": "product/spu", "target": "合成台灯", "status": "上架"}
            spec2 = tools.prepare_mutation("toggle_record_status", spu_up, context=_ctx())
            client.records[("product/spu", 50)]["price"] = 8800
            with self.assertRaises(BusinessMutationRefusedError):
                tools.execute_mutation("toggle_record_status", spec2.args, context=_ctx())

    def test_provenance_scaling_append_secret_stripping_and_ui_root_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_synthetic_release(root)
            docs = _synthetic_openapi()
            # Add system/dept update & promotion/coupon-template update-status to verify dedicated exclusion
            docs["paths"]["/admin-api/system/dept/get"] = docs["paths"]["/admin-api/hrm/employee/get"]
            docs["paths"]["/admin-api/system/dept/update"] = docs["paths"]["/admin-api/hrm/employee/update"]

            # Also verify UiSource alone (source=None) still compiles labels/scales/dicts
            from web_operation_agent_yudao.rules.ui_source import UiSource
            ui_dir = root / "ui"
            (ui_dir / "src" / "router" / "modules").mkdir(parents=True)
            (ui_dir / "src" / "router" / "modules" / "remaining.ts").write_text("export default []\n", encoding="utf-8")
            ui_obj = UiSource.read(ui_dir)
            goal_data = FakeGoalData(docs, source=None)
            goal_data._ui = ui_obj

            client = FakeYudaoClient()
            # Seed hidden secret/credential fields on the target record
            client.records[("promotion/coupon-template", 7)]["apiSecret"] = "secret-value-123"
            client.records[("promotion/coupon-template", 7)]["aesKey"] = "aes-key-456"

            tools = native_tools(client, goal_data)
            update_def = tools.get("update_record")
            port = update_def.handler.port
            self.assertIn("promotion/coupon-template", port.update_specs())
            self.assertNotIn("system/dept", port.update_specs())
            self.assertNotIn("promotion/coupon-template", port.status_specs())
            self.assertEqual(port.dedicated_tool_for("system/dept", "update"), "system_dept_update")
            self.assertEqual(port.dedicated_tool_for("promotion/coupon-template", "status"), "promotion_coupon_template_status")

            # Secret fields stripped from EffectProjection and args without tripping _SENSITIVE_KEY ValueError
            pct_inputs = {
                "entity": "promotion/coupon-template",
                "target": "合成满减券",
                "changes": [{"field": "discountPercent", "value": "85%"}],
            }
            spec_pct = tools.prepare_mutation("update_record", pct_inputs, context=_ctx())
            self.assertNotIn("apiSecret", spec_pct.args["snapshot"])
            self.assertNotIn("aesKey", spec_pct.args["snapshot"])
            self.assertIn("restricted_field_digests", spec_pct.args)
            fake_proposal = NS(effect_projection=spec_pct.effect_projection)
            # "85%" accepted when user wrote "85%" or "8.5折"
            update_def.handler.validate_provenance(pct_inputs, ("把折扣改成85%",), fake_proposal)
            update_def.handler.validate_provenance(pct_inputs, ("把折扣改成8.5折",), fake_proposal)
            # 10x inflation ("85折" when user said "8.5折") refused
            bad_10x = {
                "entity": "promotion/coupon-template",
                "target": "合成满减券",
                "changes": [{"field": "discountPercent", "value": "85折"}],
            }
            spec_10x = tools.prepare_mutation("update_record", bad_10x, context=_ctx())
            with self.assertRaises(BusinessToolRequestError):
                update_def.handler.validate_provenance(bad_10x, ("把折扣改成8.5折",), NS(effect_projection=spec_10x.effect_projection))

            # 100x inflation ("25元" when user only wrote "25分") refused; "25元" for "2500分" accepted
            yuan_inputs = {
                "entity": "promotion/coupon-template",
                "target": "合成满减券",
                "changes": [{"field": "使用门槛", "value": "25元"}],
            }
            spec_yuan = tools.prepare_mutation("update_record", yuan_inputs, context=_ctx())
            with self.assertRaises(BusinessToolRequestError):
                update_def.handler.validate_provenance(yuan_inputs, ("满25分可用",), NS(effect_projection=spec_yuan.effect_projection))
            update_def.handler.validate_provenance(yuan_inputs, ("满2500分可用",), NS(effect_projection=spec_yuan.effect_projection))

            # Append preservation vs overwrite & None-clear refusal via SkillWrites._validate_prepared_update
            from web_operation_agent.goal.skill_writes import SkillWrites

            append_inputs = {
                "entity": "promotion/coupon-template",
                "target": "合成满减券",
                "changes": [{"field": "description", "value": "原说明；限新客"}],
            }
            spec_app = tools.prepare_mutation("update_record", append_inputs, context=_ctx())
            SkillWrites._validate_prepared_update(update_def, append_inputs, ("在说明中追加：限新客",), NS(effect_projection=spec_app.effect_projection))

            overwrite_inputs = {
                "entity": "promotion/coupon-template",
                "target": "合成满减券",
                "changes": [{"field": "description", "value": "限新客"}],
            }
            spec_ovr = tools.prepare_mutation("update_record", overwrite_inputs, context=_ctx())
            with self.assertRaises(BusinessToolRequestError):
                SkillWrites._validate_prepared_update(update_def, overwrite_inputs, ("在说明中追加：限新客",), NS(effect_projection=spec_ovr.effect_projection))

            clear_inputs = {
                "entity": "promotion/coupon-template",
                "target": "合成满减券",
                "changes": [{"field": "description", "value": None}],
            }
            spec_clr = tools.prepare_mutation("update_record", clear_inputs, context=_ctx())
            with self.assertRaises(BusinessToolRequestError):
                SkillWrites._validate_prepared_update(update_def, clear_inputs, ("在说明中追加：限新客",), NS(effect_projection=spec_clr.effect_projection))

            # Hidden secret drift detected safely before dispatch
            client.records[("promotion/coupon-template", 7)]["aesKey"] = "mutated-aes-key"
            with self.assertRaises(BusinessMutationRefusedError):
                tools.execute_mutation("update_record", spec_pct.args, context=_ctx())

    def test_optional_bounds_and_jsonformat_string_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            _write_synthetic_release(Path(tmp))
            docs = _synthetic_openapi()
            # Add optional fixedEndTerm (minimum=1) and JsonFormat validStartTime (date-time)
            c_props = docs["components"]["schemas"]["CouponUpdateReq"]["properties"]
            c_props["fixedEndTerm"] = {"type": "integer", "description": "结束天数", "minimum": 1}
            c_props["validStartTime"] = {"type": "string", "format": "date-time", "description": "生效开始时间"}
            r_props = docs["components"]["schemas"]["CouponResp"]["properties"]
            r_props["fixedEndTerm"] = {"type": "integer"}
            r_props["validStartTime"] = {"type": "string"}

            from web_operation_agent_yudao.rules.ui_source import UiSource
            ui_dir = Path(tmp) / "ui"
            (ui_dir / "src" / "router" / "modules").mkdir(parents=True)
            (ui_dir / "src" / "router" / "modules" / "remaining.ts").write_text("export default []\n", encoding="utf-8")
            ui_obj = UiSource.read(ui_dir)
            goal_data = FakeGoalData(docs, source=None)
            goal_data._ui = ui_obj

            client = FakeYudaoClient()
            client.records[("promotion/coupon-template", 7)]["fixedEndTerm"] = 0
            client.records[("promotion/coupon-template", 7)]["validStartTime"] = "2026-07-10 10:00:00"

            # Simulate Yudao's asymmetric Jackson LocalDateTime deserializer:
            # GET emits @JsonFormat string ("YYYY-MM-DD HH:MM:SS"), while PUT calls getValueAsLong()
            # (valid epoch ms int -> formatted string; string -> "1970-01-01 08:00:00").
            orig_write_once = client.write_once

            def jackson_write_once(method: str, path: str, *, body: dict, params=None, operation: str = ""):
                body = dict(body)
                if path == "promotion/coupon-template/update" and "validStartTime" in body:
                    vst = body["validStartTime"]
                    if type(vst) is int:
                        from datetime import datetime
                        from zoneinfo import ZoneInfo
                        body["validStartTime"] = datetime.fromtimestamp(vst / 1000.0, tz=ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S")
                    elif isinstance(vst, str):
                        body["validStartTime"] = "1970-01-01 08:00:00"
                return orig_write_once(method, path, body=body, params=params, operation=operation)

            client.write_once = jackson_write_once

            tools = native_tools(client, goal_data)

            # Updating fixedEndTerm explicitly to 0 fails schema bound validation before card
            with self.assertRaises(BusinessToolRequestError):
                tools.prepare_mutation(
                    "update_record",
                    {
                        "entity": "promotion/coupon-template",
                        "target": "合成满减券",
                        "changes": [{"field": "fixedEndTerm", "value": 0}],
                    },
                    context=_ctx(),
                )

            # Updating usePrice omits untouched fixedEndTerm=0 and encodes validStartTime as int ms,
            # preserving "2026-07-10 10:00:00" cleanly on asymmetric readback.
            spec_up = tools.prepare_mutation(
                "update_record",
                {
                    "entity": "promotion/coupon-template",
                    "target": "合成满减券",
                    "changes": [{"field": "使用门槛", "value": "200元"}],
                },
                context=_ctx(),
            )
            self.assertNotIn("fixedEndTerm", spec_up.args["payload"])
            self.assertEqual(spec_up.args["snapshot"]["fixedEndTerm"], 0)
            self.assertIs(type(spec_up.args["payload"]["validStartTime"]), int)
            res = tools.execute_mutation("update_record", spec_up.args, context=_ctx())
            self.assertTrue(res.content["verified"])
            self.assertEqual(client.records[("promotion/coupon-template", 7)]["usePrice"], 20000)
            self.assertEqual(client.records[("promotion/coupon-template", 7)]["fixedEndTerm"], 0)
            self.assertEqual(client.records[("promotion/coupon-template", 7)]["validStartTime"], "2026-07-10 10:00:00")

            # Explicit update of @JsonFormat date-time field sends epoch ms int and matches readback string
            spec_dt = tools.prepare_mutation(
                "update_record",
                {
                    "entity": "promotion/coupon-template",
                    "target": "合成满减券",
                    "changes": [{"field": "validStartTime", "value": "2026-07-11 10:00:00"}],
                },
                context=_ctx(),
            )
            self.assertIs(type(spec_dt.args["payload"]["validStartTime"]), int)
            res_dt = tools.execute_mutation("update_record", spec_dt.args, context=_ctx())
            self.assertTrue(res_dt.content["verified"])
            self.assertEqual(client.records[("promotion/coupon-template", 7)]["validStartTime"], "2026-07-11 10:00:00")

    def test_validate_provenance_handles_candidate_dataclasses_and_existing_values(self):
        from web_operation_agent.goal.skill_writes import SkillWrites

        with tempfile.TemporaryDirectory() as tmp:
            _write_synthetic_release(Path(tmp))
            docs = copy.deepcopy(_synthetic_openapi())
            docs["components"]["schemas"]["CouponUpdateReq"]["properties"]["fixedEndTerm"] = {
                "type": "integer",
                "description": "结束天数",
            }
            docs["components"]["schemas"]["CouponResp"]["properties"]["fixedEndTerm"] = {"type": "integer"}
            goal_data = FakeGoalData(docs, source=None)
            client = FakeYudaoClient()
            client.records[("promotion/coupon-template", 7)]["fixedEndTerm"] = 7
            tools = native_tools(client, goal_data)
            update_def = tools.get("update_record")

            # 1. unit_scale == 1 integer field sourced from existing_values keyed by f_spec.name
            int_inputs = {
                "entity": "promotion/coupon-template",
                "target": "合成满减券",
                "changes": [{"field": "fixedEndTerm", "value": 12}],
            }
            spec_int = tools.prepare_mutation("update_record", int_inputs, context=_ctx())
            SkillWrites._validate_prepared_update(
                update_def,
                int_inputs,
                ("把结束天数设为参照值",),
                NS(effect_projection=spec_int.effect_projection),
                existing_values={"fixedEndTerm": ("12",), "usePrice": ("999",)},
            )

            # 2. date_kind field sourced from existing_values keyed by f_spec.name
            dt_inputs = {
                "entity": "hrm/employee",
                "target": "周敏",
                "changes": [{"field": "入职时间", "value": "2026-10-20 09:00:00"}],
            }
            spec_dt = tools.prepare_mutation("update_record", dt_inputs, context=_ctx())
            update_def.handler.validate_provenance(
                dt_inputs,
                ("把周敏入职时间改为参考值",),
                NS(effect_projection=spec_dt.effect_projection),
                existing_values={"entryTime": ("2026-10-20 09:00:00",), "mobile": ("13800000011",)},
            )

            # 3. Ungrounded numeric or mismatched candidate value still fails closed
            bad_int = {
                "entity": "promotion/coupon-template",
                "target": "合成满减券",
                "changes": [{"field": "fixedEndTerm", "value": 99}],
            }
            spec_bad = tools.prepare_mutation("update_record", bad_int, context=_ctx())
            with self.assertRaises(BusinessToolRequestError):
                update_def.handler.validate_provenance(
                    bad_int,
                    ("把结束天数改成参考值",),
                    NS(effect_projection=spec_bad.effect_projection),
                    existing_values={"fixedEndTerm": ("12",), "usePrice": ("99",)},
                )

            # 4. Append preservation works with existing_values passed explicitly
            app_inputs = {
                "entity": "promotion/coupon-template",
                "target": "合成满减券",
                "changes": [{"field": "description", "value": "原说明；补充一条"}],
            }
            spec_app = tools.prepare_mutation("update_record", app_inputs, context=_ctx())
            update_def.handler.validate_provenance(
                app_inputs,
                ("在说明后补充：补充一条",),
                NS(effect_projection=spec_app.effect_projection),
                existing_values={"description": ("原说明",), "usePrice": ("100",)},
            )

    def test_step13_update_for_edit_aggregates_composite_salary_statuses_and_relations(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_synthetic_release(root)
            java_base = root / "server" / "yudao-module-agg" / "src" / "main" / "java" / "pkg"
            for sub in ("vo", "ctrl", "svc"):
                (java_base / sub).mkdir(parents=True, exist_ok=True)
            (java_base / "vo" / "CandidateVO.java").write_text("package pkg.vo;\npublic class CandidateSaveReqVO { private Long id; private String name; private Integer education; }\n", encoding="utf-8")
            (java_base / "ctrl" / "CandidateController.java").write_text(
                'package pkg.ctrl;\nimport pkg.vo.*;\n@RequestMapping("/hrm/recruit/candidate")\npublic class CandidateController {\n'
                '  private HrmRecruitCandidateService candService;\n'
                '  @PutMapping("/update") public CommonResult<Boolean> upd(@RequestBody CandidateSaveReqVO req) { candService.updateCandidate(req); return success(true); }\n}\n',
                encoding="utf-8",
            )
            (java_base / "svc" / "HrmRecruitCandidateServiceImpl.java").write_text(
                "package pkg.svc;\npublic class HrmRecruitCandidateServiceImpl implements HrmRecruitCandidateService {\n"
                "  private CandidateMapper candidateMapper;\n"
                "  public void updateCandidate(CandidateSaveReqVO req) { candidateMapper.updateForEdit(req); }\n}\n",
                encoding="utf-8",
            )
            (java_base / "vo" / "ErpPOVO.java").write_text(
                "package pkg.vo;\npublic class ErpPurchaseOrderSaveReqVO {\n  private Long id; private Long accountId; private java.util.List<Item> items;\n"
                "  public static class Item { private Long id; private Long productId; private java.math.BigDecimal count; private String remark; }\n}\n"
                "public class ErpPurchaseOrderRespVO {\n  private Long id; private Long accountId; private java.util.List<Item> items;\n"
                "  public static class Item { private Long id; private Long productId; private java.math.BigDecimal count; private String remark; }\n}\n",
                encoding="utf-8",
            )
            (java_base / "ctrl" / "ErpPOController.java").write_text(
                'package pkg.ctrl;\nimport pkg.vo.*;\n@RequestMapping("/erp/purchase-order")\npublic class ErpPOController {\n'
                '  private ErpPurchaseOrderService poService;\n'
                '  @GetMapping("/get") public CommonResult<ErpPurchaseOrderRespVO> get(Long id) { return null; }\n'
                '  @PutMapping("/update") public CommonResult<Boolean> upd(@RequestBody ErpPurchaseOrderSaveReqVO req) { poService.updatePurchaseOrder(req); return success(true); }\n}\n',
                encoding="utf-8",
            )
            (java_base / "svc" / "ErpPurchaseOrderServiceImpl.java").write_text(
                "package pkg.svc;\npublic class ErpPurchaseOrderServiceImpl implements ErpPurchaseOrderService {\n"
                "  private PoItemMapper poItemMapper;\n"
                "  public void updatePurchaseOrder(ErpPurchaseOrderSaveReqVO req) { poItemMapper.updateBatch(null); }\n}\n",
                encoding="utf-8",
            )

            docs = {
                "paths": {
                    "/admin-api/hrm/recruit/candidate/page": {"get": {"parameters": [], "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/ListPage"}}}}}}},
                    "/admin-api/hrm/recruit/candidate/get": {"get": {"responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CandGet"}}}}}}},
                    "/admin-api/hrm/recruit/candidate/update": {"put": {"tags": ["管理后台 - 候选人"], "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/CandReq"}}}}, "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultBoolean"}}}}}}},
                    "/admin-api/erp/purchase-order/page": {"get": {"parameters": [], "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/ListPage"}}}}}}},
                    "/admin-api/erp/purchase-order/get": {"get": {"responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/POGet"}}}}}}},
                    "/admin-api/erp/purchase-order/update": {"put": {"tags": ["管理后台 - 采购订单"], "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/POReq"}}}}, "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultBoolean"}}}}}}},
                    "/admin-api/fms/config/account-set/simple-list": {"get": {"responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/ListPage"}}}}}}},
                    "/admin-api/fms/voucher/page": {"get": {"parameters": [{"name": "accountSetId", "in": "query", "required": True, "schema": {"type": "integer"}}], "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/ListPage"}}}}}}},
                    "/admin-api/fms/voucher/get": {"get": {"parameters": [{"name": "accountSetId", "in": "query", "required": True, "schema": {"type": "integer"}}, {"name": "id", "in": "query", "required": True, "schema": {"type": "integer"}}], "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/VoucherGet"}}}}}}},
                    "/admin-api/fms/voucher/update": {"put": {"tags": ["管理后台 - 会计凭证"], "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/VoucherReq"}}}}, "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultBoolean"}}}}}}},
                    "/admin-api/hrm/salary/employee-info/page": {"get": {"parameters": [], "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/ListPage"}}}}}}},
                    "/admin-api/hrm/salary/employee-info/get": {"get": {"parameters": [{"name": "employeeId", "in": "query", "required": True, "schema": {"type": "integer"}}], "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/SalGet"}}}}}}},
                    "/admin-api/hrm/salary/employee-info/update": {"put": {"tags": ["管理后台 - 员工薪资"], "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/SalReq"}}}}, "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultLong"}}}}}}},
                    "/admin-api/mes/dv/check-plan/page": {"get": {"parameters": [], "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/ListPage"}}}}}}},
                    "/admin-api/mes/dv/check-plan/get": {"get": {"responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/PlanGet"}}}}}}},
                    "/admin-api/mes/dv/check-plan/enable": {"put": {"tags": ["管理后台 - 点检计划"], "parameters": [{"name": "id", "in": "query", "required": True, "schema": {"type": "integer"}}], "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultBoolean"}}}}}}},
                    "/admin-api/mes/dv/check-plan/disable": {"put": {"tags": ["管理后台 - 点检计划"], "parameters": [{"name": "id", "in": "query", "required": True, "schema": {"type": "integer"}}], "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultBoolean"}}}}}}},
                    "/admin-api/erp/account/page": {"get": {"parameters": [], "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/ListPage"}}}}}}},
                    "/admin-api/erp/account/get": {"get": {"responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/AcctGet"}}}}}}},
                    "/admin-api/erp/account/update-default-status": {"put": {"tags": ["管理后台 - 结算账户"], "parameters": [{"name": "id", "in": "query", "required": True, "schema": {"type": "integer"}}, {"name": "defaultStatus", "in": "query", "required": True, "schema": {"type": "boolean"}}], "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultBoolean"}}}}}}},
                    "/admin-api/system/user/page": {"get": {"parameters": [], "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/ListPage"}}}}}}},
                    "/admin-api/system/user/get": {"get": {"responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CandGet"}}}}}}},
                    "/admin-api/system/role/simple-list": {"get": {"responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/ListPage"}}}}}}},
                    "/admin-api/system/permission/assign-user-role": {"post": {"tags": ["管理后台 - 权限"], "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/AssignRoleReq"}}}}, "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultBoolean"}}}}}}},
                    "/admin-api/system/permission/list-user-roles": {"get": {"parameters": [{"name": "userId", "in": "query", "required": True, "schema": {"type": "integer"}}], "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/SetLong"}}}}}}},
                },
                "components": {"schemas": {
                    "CommonResultBoolean": {"type": "object", "properties": {"code": {"type": "integer"}, "data": {"type": "boolean"}}},
                    "CommonResultLong": {"type": "object", "properties": {"code": {"type": "integer"}, "data": {"type": "integer"}}},
                    "ListPage": {"type": "object", "properties": {"data": {"type": "object", "properties": {"list": {"type": "array", "items": {"type": "object"}}}}}},
                    "SetLong": {"type": "object", "properties": {"code": {"type": "integer"}, "data": {"type": "array", "items": {"type": "integer"}}}},
                    "CandReq": {"type": "object", "required": ["id", "name"], "properties": {"id": {"type": "integer"}, "name": {"type": "string"}, "education": {"type": "integer"}}},
                    "CandGet": {"type": "object", "properties": {"data": {"type": "object", "properties": {"id": {"type": "integer"}, "name": {"type": "string"}, "nickname": {"type": "string"}, "education": {"type": "integer"}}}}},
                    "POItem": {"type": "object", "properties": {"id": {"type": "integer"}, "productId": {"type": "integer"}, "count": {"type": "number"}, "remark": {"type": "string"}}},
                    "POReq": {"type": "object", "required": ["id"], "properties": {"id": {"type": "integer"}, "accountId": {"type": "integer"}, "items": {"type": "array", "items": {"$ref": "#/components/schemas/POItem"}}}},
                    "POGet": {"type": "object", "properties": {"data": {"type": "object", "properties": {"id": {"type": "integer"}, "no": {"type": "string"}, "accountId": {"type": "integer"}, "totalPrice": {"type": "number"}, "items": {"type": "array", "items": {"$ref": "#/components/schemas/POItem"}}}}}},
                    "Aux": {"type": "object", "properties": {"id": {"type": "integer"}, "typeId": {"type": "integer"}, "itemId": {"type": "integer"}}},
                    "VEntry": {"type": "object", "properties": {"id": {"type": "integer"}, "digest": {"type": "string"}, "debitAmount": {"type": "number"}, "auxiliaries": {"type": "array", "items": {"$ref": "#/components/schemas/Aux"}}}},
                    "VoucherReq": {"type": "object", "required": ["id", "accountSetId"], "properties": {"id": {"type": "integer"}, "accountSetId": {"type": "integer"}, "entries": {"type": "array", "items": {"$ref": "#/components/schemas/VEntry"}}}},
                    "VoucherGet": {"type": "object", "properties": {"data": {"type": "object", "properties": {"id": {"type": "integer"}, "accountSetId": {"type": "integer"}, "voucherWordName": {"type": "string"}, "voucherNumber": {"type": "integer"}, "entries": {"type": "array", "items": {"$ref": "#/components/schemas/VEntry"}}}}}},
                    "OptItem": {"type": "object", "properties": {"code": {"type": "integer"}, "name": {"type": "string"}, "value": {"type": "number"}}},
                    "SalReq": {"type": "object", "required": ["employeeId", "recordType", "changeReason"], "properties": {"employeeId": {"type": "integer"}, "recordType": {"type": "integer"}, "changeReason": {"type": "integer"}, "salaryOptions": {"type": "array", "items": {"$ref": "#/components/schemas/OptItem"}}}},
                    "SalGet": {"type": "object", "properties": {"data": {"type": "object", "properties": {"id": {"type": "integer"}, "employeeId": {"type": "integer"}, "employeeName": {"type": "string"}, "changeReason": {"type": "integer"}, "regularSalary": {"type": "number"}, "salaryOptions": {"type": "array", "items": {"$ref": "#/components/schemas/OptItem"}}}}}},
                    "PlanGet": {"type": "object", "properties": {"data": {"type": "object", "properties": {"id": {"type": "integer"}, "name": {"type": "string"}, "status": {"type": "integer"}}}}},
                    "AcctGet": {"type": "object", "properties": {"data": {"type": "object", "properties": {"id": {"type": "integer"}, "name": {"type": "string"}, "defaultStatus": {"type": "boolean"}}}}},
                    "AssignRoleReq": {"type": "object", "properties": {"userId": {"type": "integer"}, "roleIds": {"type": "array", "items": {"type": "integer"}}}},
                }},
            }

            class AggClient(FakeYudaoClient):
                def fenced_read_only(self, _writing_gets=()):
                    from contextlib import nullcontext
                    return nullcontext()

                def __init__(self):
                    super().__init__()
                    self.user_roles = {80: [1]}
                    self.change_records = {}
                    self.records[("hrm/recruit/candidate", 60)] = {"id": 60, "name": "常予宸", "education": 2}
                    self.records[("erp/purchase-order", 61)] = {
                        "id": 61, "no": "PO-61", "accountId": 99, "totalPrice": 300,
                        "items": [{"id": 1, "productId": 10, "count": 2, "remark": "A"}, {"id": 2, "productId": 20, "count": 1, "remark": "B"}],
                    }
                    self.records[("fms/voucher", 62)] = {
                        "id": 62, "accountSetId": 5, "voucherWordName": "记", "voucherNumber": 1,
                        "entries": [
                            {"id": 11, "digest": "差旅", "debitAmount": 100, "auxiliaries": [{"id": 101, "typeId": 1, "itemId": 7}]},
                            {"id": 12, "digest": "银行", "debitAmount": 0, "auxiliaries": []},
                        ],
                    }
                    self.records[("hrm/salary/employee-info", 63)] = {
                        "id": 900, "employeeId": 63, "employeeName": "于振宁", "changeReason": 2, "regularSalary": 8000,
                        "salaryOptions": [{"code": 10101, "name": "基本工资", "value": 8000}],
                    }
                    self.records[("mes/dv/check-plan", 64)] = {"id": 64, "name": "月度点检", "status": 1}
                    self.records[("erp/account", 65)] = {"id": 65, "name": "工行主账户", "defaultStatus": False}
                    self.records[("system/user", 80)] = {"id": 80, "name": "李明", "nickname": "李明"}

                def get(self, path: str, **params):
                    if path == "fms/config/account-set/simple-list":
                        return [{"id": 5, "name": "主账套"}]
                    if path == "fms/voucher/get":
                        assert params.get("accountSetId") == 5
                        return copy.deepcopy(self.records[("fms/voucher", int(params["id"]))])
                    if path == "hrm/salary/employee-info/get":
                        return copy.deepcopy(self.records[("hrm/salary/employee-info", int(params["employeeId"]))])
                    if path == "hrm/salary/change-record/get":
                        return copy.deepcopy(self.change_records[int(params["id"])])
                    if path == "system/role/simple-list":
                        return [{"id": 1, "name": "普通员工"}, {"id": 2, "name": "财务主管"}]
                    if path == "system/permission/list-user-roles":
                        return list(self.user_roles[int(params["userId"])])
                    return super().get(path, **params)

                def write_once(self, method: str, path: str, *, body: dict, params=None, operation: str = "", expect_result: str = ""):
                    if path == "hrm/salary/employee-info/update":
                        self.writes.append((method, path, copy.deepcopy(body), params, operation))
                        self.change_records[701] = {"id": 701, "employeeId": body["employeeId"], "salaryOptions": copy.deepcopy(body["salaryOptions"])}
                        return 701
                    if path == "mes/dv/check-plan/disable":
                        self.records[("mes/dv/check-plan", int(params["id"]))]["status"] = 0
                        return True
                    if path == "erp/account/update-default-status":
                        self.records[("erp/account", int(params["id"]))]["defaultStatus"] = params["defaultStatus"]
                        return True
                    if path == "system/permission/assign-user-role":
                        self.user_roles[int(body["userId"])] = list(body["roleIds"])
                        return True
                    if path == "erp/purchase-order/update":
                        rec = self.records[("erp/purchase-order", body["id"])]
                        rec.update(copy.deepcopy(body))
                        rec["totalPrice"] = sum(float(i["count"]) * 100 for i in rec["items"])
                        return True
                    if path == "fms/voucher/update":
                        assert body.get("accountSetId") == 5
                        self.records[("fms/voucher", body["id"])].update(copy.deepcopy(body))
                        return True
                    return super().write_once(method, path, body=body, params=params, operation=operation)

            source = YudaoSource(root, release="v-step13-agg")
            client = AggClient()
            tools = native_tools(client, FakeGoalData(docs, source=source))

            # Cat 2 updateForEdit candidate
            c_spec = tools.prepare_mutation("update_record", {"entity": "hrm/recruit/candidate", "target": "常予宸", "changes": [{"field": "education", "value": 4}]}, context=_ctx())
            self.assertTrue(tools.execute_mutation("update_record", c_spec.args, context=_ctx()).content["verified"])
            self.assertEqual(client.records[("hrm/recruit/candidate", 60)]["education"], 4)

            # Cat 3 ERP PO child item update preserving untouched accountId & line #2
            po_spec = tools.prepare_mutation(
                "update_record",
                {"entity": "erp/purchase-order", "target": "PO-61", "line_changes": [{"collection": "items", "match": "#1", "changes": [{"field": "count", "value": 5}]}]},
                context=_ctx(),
            )
            self.assertTrue(tools.execute_mutation("update_record", po_spec.args, context=_ctx()).content["verified"])
            self.assertEqual(client.records[("erp/purchase-order", 61)]["accountId"], 99)
            self.assertEqual(client.records[("erp/purchase-order", 61)]["items"][1]["remark"], "B")

            # Cat 3 FMS voucher composite (accountSetId, id) + 2-level auxiliaries preserved
            fv_spec = tools.prepare_mutation(
                "update_record",
                {"entity": "fms/voucher", "target": "记-1", "line_changes": [{"collection": "entries", "match": "差旅", "changes": [{"field": "debitAmount", "value": 250}]}]},
                context=_ctx(),
            )
            self.assertTrue(tools.execute_mutation("update_record", fv_spec.args, context=_ctx()).content["verified"])
            self.assertEqual(client.records[("fms/voucher", 62)]["entries"][0]["auxiliaries"][0]["itemId"], 7)

            # Cat 3 Salary change-record readback
            sal_spec = tools.prepare_mutation(
                "update_record",
                {"entity": "hrm/salary/employee-info", "target": "于振宁", "line_changes": [{"collection": "salaryOptions", "match": "基本工资", "changes": [{"field": "value", "value": 9500}]}]},
                context=_ctx(),
            )
            sal_res = tools.execute_mutation("update_record", sal_spec.args, context=_ctx())
            self.assertTrue(sal_res.content["verified"])
            self.assertEqual(client.change_records[701]["salaryOptions"][0]["value"], 9500)

            # Cat 4 split disable, boolean query toggle, and ERP status redirect
            dis_spec = tools.prepare_mutation("toggle_record_status", {"entity": "mes/dv/check-plan", "target": "月度点检", "status": "关闭"}, context=_ctx())
            self.assertTrue(tools.execute_mutation("toggle_record_status", dis_spec.args, context=_ctx()).content["verified"])
            self.assertEqual(client.records[("mes/dv/check-plan", 64)]["status"], 0)
            acc_spec = tools.prepare_mutation("toggle_record_status", {"entity": "erp/account", "target": "工行主账户", "status": "开启"}, context=_ctx())
            self.assertTrue(tools.execute_mutation("toggle_record_status", acc_spec.args, context=_ctx()).content["verified"])
            self.assertTrue(client.records[("erp/account", 65)]["defaultStatus"])
            with self.assertRaises(BusinessToolRequestError) as erp_exc:
                tools.prepare_mutation("toggle_record_status", {"entity": "erp/purchase-order", "target": "PO-61", "status": "关闭"}, context=_ctx())
            self.assertIn("erp_document_status", str(erp_exc.exception))

            # Cat 4b relation assignment + reconciler checks
            rel_spec = tools.prepare_mutation(
                "assign_record_relations",
                {"entity": "system/user", "target": "李明", "relation": "roleIds", "items": ["财务主管"]},
                context=_ctx(),
            )
            self.assertTrue(tools.execute_mutation("assign_record_relations", rel_spec.args, context=_ctx()).content["verified"])
            self.assertEqual(client.user_roles[80], [2])

            from web_operation_agent_yudao.host.reconciliation import YudaoMutationReconciler
            reconciler = YudaoMutationReconciler(
                client,
                NS(validate=lambda *a, **kw: None),
                supported_tools=frozenset({"create_record", "assign_record_relations"}),
            )
            self.assertEqual(
                reconciler.reconcile(
                    "assign_record_relations",
                    {"entity": "system/user", "id": 80, "read_path": "system/permission/list-user-roles", "id_param": "userId", "expected": {"roleIds": [2]}},
                    evidence={},
                    principal=_ctx().principal,
                ).outcome,
                "completed",
            )
            self.assertEqual(
                reconciler.reconcile(
                    "create_record",
                    {"entity": "hrm/recruit/candidate", "id": 9999, "expected": {"name": "不存在"}},
                    evidence={},
                    principal=_ctx().principal,
                ).outcome,
                "failed",
            )

    def test_w0_put_1n_projection_direct_id_list_and_unreadable_agg_guard(self):
        from web_operation_agent.business.convention_writes import ConventionUpdateHandler

        with tempfile.TemporaryDirectory() as tmp:
            troot = Path(tmp)
            _write_synthetic_release(troot)
            mod = troot / "server/yudao-module-oa/src/main/java/cn/iocoder/yudao/module/oa"
            for sub in ("controller/admin/task/vo", "service/task", "dal/dataobject/task"):
                (mod / sub).mkdir(parents=True, exist_ok=True)
            (mod / "dal/dataobject/task/OaTaskDO.java").write_text(
                "@TableName(\"oa_task\")\npublic class OaTaskDO { private Long id; private String title; }\n",
                encoding="utf-8",
            )
            (mod / "dal/dataobject/task/OaTaskReceiverDO.java").write_text(
                "@TableName(\"oa_task_receiver\")\npublic class OaTaskReceiverDO { private Long id; private Long taskId; private Long userId; }\n",
                encoding="utf-8",
            )
            (mod / "service/task/OaTaskServiceImpl.java").write_text(
                "public class OaTaskServiceImpl implements OaTaskService {\n"
                "  private OaTaskMapper taskMapper;\n"
                "  private OaTaskReceiverMapper taskReceiverMapper;\n"
                "  public void updateTask(OaTaskSaveReqVO reqVO) {\n"
                "    taskMapper.updateById(BeanUtils.toBean(reqVO, OaTaskDO.class));\n"
                "    taskReceiverMapper.insertBatch(reqVO.getReceiverUserIds());\n"
                "  }\n"
                "}\n",
                encoding="utf-8",
            )
            (mod / "controller/admin/task/OaTaskController.java").write_text(
                "package p;\n@RequestMapping(\"/oa/task\") @RestController public class OaTaskController {\n"
                "  private OaTaskService taskService;\n"
                "  @PutMapping(\"/update\") public CommonResult<Boolean> update(@RequestBody OaTaskSaveReqVO reqVO) { taskService.updateTask(reqVO); return success(true); }\n"
                "}\n",
                encoding="utf-8",
            )
            (mod / "controller/admin/task/BadAggController.java").write_text(
                "package p;\n@RequestMapping(\"/oa/badagg\") @RestController public class BadAggController {\n"
                "  @PutMapping(\"/update\") public CommonResult<Boolean> update(@RequestBody BadAggReqVO reqVO) { return success(true); }\n"
                "}\n",
                encoding="utf-8",
            )

            class ProjClient(FakeYudaoClient):
                def __init__(self):
                    super().__init__()
                    self.records[("oa/task", 77)] = {
                        "id": 77,
                        "title": "原任务",
                        "receivers": [{"id": 1, "userId": 9}],
                    }

                def get(self, path: str, **params):
                    if path == "system/user/simple-list":
                        return [{"id": 9, "nickname": "管理员"}, {"id": 10, "nickname": "李四"}]
                    return super().get(path, **params)

                def write_once(self, method: str, path: str, *, body: dict, params=None, operation: str = ""):
                    if path == "oa/task/update":
                        rec = self.records[("oa/task", body["id"])]
                        rec["title"] = body.get("title", rec["title"])
                        rec["receivers"] = [{"id": i + 1, "userId": uid} for i, uid in enumerate(body.get("receiverUserIds") or ())]
                        return True
                    return super().write_once(method, path, body=body, params=params, operation=operation)

            docs = {
                "paths": {
                    "/admin-api/system/user/simple-list": {"get": {"responses": {"200": {"content": {"*/*": {"schema": {"type": "array"}}}}}}},
                    "/admin-api/oa/task/get": {"get": {"responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/OaTaskResp"}}}}}}},
                    "/admin-api/oa/task/page": {
                        "get": {
                            "parameters": [{"name": "name", "in": "query"}, {"name": "pageNo", "in": "query"}, {"name": "pageSize", "in": "query"}],
                            "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/OaTaskPageResp"}}}}},
                        }
                    },
                    "/admin-api/oa/task/update": {
                        "put": {
                            "tags": ["管理后台 - OA 任务"],
                            "requestBody": {"content": {"application/json": {"schema": {
                                "type": "object", "required": ["id"],
                                "properties": {
                                    "id": {"type": "integer"},
                                    "title": {"type": "string"},
                                    "receiverUserIds": {"type": "array", "items": {"type": "integer"}},
                                },
                            }}}},
                            "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultBoolean"}}}}},
                        }
                    },
                    "/admin-api/oa/badagg/get": {"get": {"responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/BadAggResp"}}}}}}},
                    "/admin-api/oa/badagg/update": {
                        "put": {
                            "tags": ["管理后台 - 缺失回读子表"],
                            "requestBody": {"content": {"application/json": {"schema": {
                                "type": "object", "required": ["id"],
                                "properties": {
                                    "id": {"type": "integer"},
                                    "projects": {"type": "array", "items": {"$ref": "#/components/schemas/BadProjItem"}},
                                },
                            }}}},
                            "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultBoolean"}}}}},
                        }
                    },
                },
                "components": {
                    "schemas": {
                        "CommonResultBoolean": {"type": "object", "properties": {"code": {"type": "integer"}, "data": {"type": "boolean"}}},
                        "OaTaskReceiverItem": {"type": "object", "properties": {"id": {"type": "integer"}, "userId": {"type": "integer"}}},
                        "OaTaskResp": {"type": "object", "properties": {"data": {"type": "object", "properties": {
                            "id": {"type": "integer"}, "title": {"type": "string"},
                            "receivers": {"type": "array", "items": {"$ref": "#/components/schemas/OaTaskReceiverItem"}},
                        }}}},
                        "OaTaskPageResp": {"type": "object", "properties": {"data": {"type": "object", "properties": {
                            "list": {"type": "array", "items": {"$ref": "#/components/schemas/OaTaskResp"}}, "total": {"type": "integer"},
                        }}}},
                        "BadProjItem": {"type": "object", "properties": {"name": {"type": "string"}}},
                        "BadAggResp": {"type": "object", "properties": {"data": {"type": "object", "properties": {"id": {"type": "integer"}, "otherList": {"type": "array", "items": {"$ref": "#/components/schemas/BadProjItem"}}}}}},
                    }
                },
            }
            client = ProjClient()
            port = YudaoConventionWritePort(client, FakeGoalData(docs, source=YudaoSource(troot, release="v-w0-1n")))
            self.assertNotIn("oa/badagg", port.aggregate_update_specs())
            spec = port.update_specs()["oa/task"]
            self.assertEqual(spec.resolve_field("receiverUserIds").readback_projection, ("receivers", "userId"))
            self.assertEqual(spec.resolve_field("receiverUserIds").reference_entity, "system/user")
            self.assertTrue(any(s.target == "oa_task_receiver" for s in spec.side_effects))
            handler = ConventionUpdateHandler(port)
            prop = handler.prepare(
                {"entity": "oa/task", "target": "原任务（ID=77）", "changes": [{"field": "receiverUserIds", "value": ["李四"]}]},
                context=_ctx(),
            )
            self.assertEqual(prop.args["payload"]["receiverUserIds"], [10])
            self.assertTrue(any(d.kind == "side_effect" for d in prop.details))
            client.write_once("PUT", "oa/task/update", body=prop.args["payload"])
            after = client.get("oa/task/get", id=77)
            from web_operation_agent.business.convention_writes import extract_projected_field_value
            self.assertEqual(extract_projected_field_value(port, spec, spec.resolve_field("receiverUserIds"), after), [10])

    def test_w0_f2_dual_source_fk_agreement_contradiction_and_polymorphic(self):
        with tempfile.TemporaryDirectory() as tmp:
            troot = Path(tmp)
            _write_synthetic_release(troot)
            mod = troot / "server/yudao-module-demo/src/main/java/cn/iocoder/yudao/module/demo"
            (mod / "controller/admin/order").mkdir(parents=True, exist_ok=True)
            (mod / "service/order").mkdir(parents=True, exist_ok=True)
            (mod / "service/partner").mkdir(parents=True, exist_ok=True)
            (mod / "service/vendor").mkdir(parents=True, exist_ok=True)
            (mod / "service/partner/DemoPartnerServiceImpl.java").write_text(
                "public class DemoPartnerServiceImpl implements DemoPartnerService { public void validatePartnerExists(Long id) {} }\n",
                encoding="utf-8",
            )
            (mod / "service/vendor/DemoVendorServiceImpl.java").write_text(
                "public class DemoVendorServiceImpl implements DemoVendorService { public void validateVendorExists(Long id) {} }\n",
                encoding="utf-8",
            )
            (mod / "service/order/DemoOrderServiceImpl.java").write_text(
                "public class DemoOrderServiceImpl implements DemoOrderService {\n"
                "  private DemoOrderMapper orderMapper;\n"
                "  private DemoPartnerService partnerService;\n"
                "  private DemoVendorService vendorService;\n"
                "  public Long createOrder(DemoOrderSaveReqVO reqVO) {\n"
                "    partnerService.validatePartnerExists(reqVO.getClientPartnerId());\n"
                "    vendorService.validateVendorExists(reqVO.getMixedPartyId());\n"
                "    orderMapper.insert(null);\n"
                "    return 1L;\n"
                "  }\n"
                "}\n",
                encoding="utf-8",
            )
            (mod / "controller/admin/order/DemoPartnerController.java").write_text(
                "package p;\n@RequestMapping(\"/demo/partner\") @RestController public class DemoPartnerController {\n"
                "  private DemoPartnerService demoPartnerService;\n"
                "  @GetMapping(\"/simple-list\") public Object list() { return demoPartnerService.list(); }\n"
                "}\n",
                encoding="utf-8",
            )
            (mod / "controller/admin/order/DemoVendorController.java").write_text(
                "package p;\n@RequestMapping(\"/demo/vendor\") @RestController public class DemoVendorController {\n"
                "  private DemoVendorService demoVendorService;\n"
                "  @GetMapping(\"/simple-list\") public Object list() { return demoVendorService.list(); }\n"
                "}\n",
                encoding="utf-8",
            )
            (mod / "controller/admin/order/DemoOrderController.java").write_text(
                "package p;\n@RequestMapping(\"/demo/order\") @RestController public class DemoOrderController {\n"
                "  private DemoOrderService demoOrderService;\n"
                "  @PostMapping(\"/create\") public CommonResult<Long> create(@RequestBody DemoOrderSaveReqVO reqVO) { return success(demoOrderService.createOrder(reqVO)); }\n"
                "}\n",
                encoding="utf-8",
            )
            ui_api_dir = troot / "ui/src/api/demo"
            ui_view_dir = troot / "ui/src/views/demo/order"
            ui_api_dir.mkdir(parents=True, exist_ok=True)
            ui_view_dir.mkdir(parents=True, exist_ok=True)
            (ui_api_dir / "order.ts").write_text("export const createOrder = (data: any) => request.post({ url: '/demo/order/create', data })\n", encoding="utf-8")
            (ui_api_dir / "partner.ts").write_text("export const getPartnerSimpleList = () => request.get({ url: '/demo/partner/simple-list' })\n", encoding="utf-8")
            (ui_view_dir / "OrderForm.vue").write_text(
                "<template><el-form :model=\"formData\">"
                "<el-form-item label=\"伙伴\" prop=\"clientPartnerId\"><el-select v-model=\"formData.clientPartnerId\"><el-option v-for=\"p in partnerList\" :value=\"p.id\" /></el-select></el-form-item>"
                "<el-form-item label=\"矛盾\" prop=\"mixedPartyId\"><el-select v-model=\"formData.mixedPartyId\"><el-option v-for=\"m in mixedList\" :value=\"m.id\" /></el-select></el-form-item>"
                "</el-form></template>\n<script setup lang=\"ts\">\n"
                "import * as OrderApi from '@/api/demo/order'\n"
                "import * as PartnerApi from '@/api/demo/partner'\n"
                "const load = async () => { partnerList.value = await PartnerApi.getPartnerSimpleList(); mixedList.value = await PartnerApi.getPartnerSimpleList(); }\n"
                "const submit = async () => { await OrderApi.createOrder(formData.value) }\n"
                "</script>\n",
                encoding="utf-8",
            )
            docs = {
                "paths": {
                    "/admin-api/demo/partner/simple-list": {"get": {"responses": {"200": {"content": {"*/*": {"schema": {"type": "array"}}}}}}},
                    "/admin-api/demo/vendor/simple-list": {"get": {"responses": {"200": {"content": {"*/*": {"schema": {"type": "array"}}}}}}},
                    "/admin-api/demo/order/get": {"get": {"responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/OrderResp"}}}}}}},
                    "/admin-api/demo/order/create": {
                        "post": {
                            "tags": ["管理后台 - 测试订单"],
                            "requestBody": {"content": {"application/json": {"schema": {
                                "type": "object", "required": ["clientPartnerId"],
                                "properties": {
                                    "clientPartnerId": {"type": "integer"},
                                    "mixedPartyId": {"type": "integer"},
                                    "bizType": {"type": "integer"},
                                    "bizId": {"type": "integer"},
                                },
                            }}}},
                            "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultLong"}}}}},
                        }
                    },
                },
                "components": {
                    "schemas": {
                        "CommonResultLong": {"type": "object", "properties": {"code": {"type": "integer"}, "data": {"type": "integer"}}},
                        "OrderResp": {"type": "object", "properties": {"data": {"type": "object", "properties": {
                            "id": {"type": "integer"}, "clientPartnerId": {"type": "integer"}, "mixedPartyId": {"type": "integer"},
                            "bizType": {"type": "integer"}, "bizId": {"type": "integer"},
                        }}}},
                    }
                },
            }
            port = YudaoConventionWritePort(FakeYudaoClient(), FakeGoalData(docs, source=YudaoSource(troot, release="v-w0-f2")))
            sp = port.create_specs()["demo/order"]
            self.assertEqual(sp.resolve_field("clientPartnerId").reference_entity, "demo/partner")
            self.assertEqual(sp.resolve_field("mixedPartyId").reference_entity, "")
            self.assertEqual(sp.resolve_field("bizId").reference_entity, "")

    def test_w0_f3_string_array_empty_list_default_and_encode(self):
        from web_operation_agent.business.compiled_writes import CompiledCreateHandler

        with tempfile.TemporaryDirectory() as tmp:
            troot = Path(tmp)
            _write_synthetic_release(troot)
            ui_api_dir = troot / "ui/src/api/oa"
            ui_view_dir = troot / "ui/src/views/oa/note"
            ui_api_dir.mkdir(parents=True, exist_ok=True)
            ui_view_dir.mkdir(parents=True, exist_ok=True)
            (ui_api_dir / "note.ts").write_text("export const createNote = (data: any) => request.post({ url: '/oa/note/create', data })\n", encoding="utf-8")
            (ui_view_dir / "NoteForm.vue").write_text(
                "<template><el-form :model=\"formData\"></el-form></template>\n<script setup lang=\"ts\">\n"
                "import * as NoteApi from '@/api/oa/note'\n"
                "const formData = ref<any>({\n  title: '',\n  fileUrls: [] as string[],\n})\n"
                "const handleAddRow = () => { const row = { tags: [] }; formData.value.items.push(row) }\n"
                "const submit = async () => { await NoteApi.createNote(formData.value) }\n"
                "</script>\n",
                encoding="utf-8",
            )
            docs = {
                "paths": {
                    "/admin-api/oa/note/get": {"get": {"responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/NoteResp"}}}}}}},
                    "/admin-api/oa/note/create": {
                        "post": {
                            "tags": ["管理后台 - 笔记"],
                            "requestBody": {"content": {"application/json": {"schema": {
                                "type": "object", "required": ["title", "fileUrls"],
                                "properties": {"title": {"type": "string"}, "fileUrls": {"type": "array", "items": {"type": "string"}}},
                            }}}},
                            "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultLong"}}}}},
                        }
                    },
                },
                "components": {
                    "schemas": {
                        "CommonResultLong": {"type": "object", "properties": {"code": {"type": "integer"}, "data": {"type": "integer"}}},
                        "NoteResp": {"type": "object", "properties": {"data": {"type": "object", "properties": {
                            "id": {"type": "integer"}, "title": {"type": "string"}, "fileUrls": {"type": "array", "items": {"type": "string"}},
                        }}}},
                    }
                },
            }
            port = YudaoConventionWritePort(FakeYudaoClient(), FakeGoalData(docs, source=YudaoSource(troot, release="v-w0-f3")))
            sp = port.create_specs()["oa/note"]
            f_spec = sp.resolve_field("fileUrls")
            self.assertEqual(f_spec.kind, "string_array")
            d_spec = next(d for d in sp.defaults if d.field == "fileUrls")
            self.assertEqual(d_spec.value, [])
            self.assertEqual(d_spec.display, "[]（空列表）")
            val, _old, disp, _b = port.encode_field(sp, f_spec, ["https://a.test/1.png"], {"fileUrls": []})
            self.assertEqual(val, ["https://a.test/1.png"])
            self.assertIn("https://a.test/1.png", disp)
            with self.assertRaises(BusinessToolRequestError):
                port.encode_field(sp, f_spec, [123], {"fileUrls": []})
            handler = CompiledCreateHandler(port)
            prop = handler.prepare({"entity": "oa/note", "fields": [{"field": "title", "value": "随记"}]}, context=_ctx())
            self.assertEqual(prop.args["payload"]["fileUrls"], [])

    def test_w0_assert_true_rules_and_directory_line_formatting(self):
        from web_operation_agent_yudao.writes.convention_writes import build_yudao_write_directory
        from web_operation_agent_yudao.executor.domain_toolpacks import format_write_entry_line

        with tempfile.TemporaryDirectory() as tmp:
            troot = Path(tmp)
            _write_synthetic_release(troot)
            mod = troot / "server/yudao-module-oa/src/main/java/cn/iocoder/yudao/module/oa"
            (mod / "controller/admin/rep/vo").mkdir(parents=True, exist_ok=True)
            (mod / "dal/dataobject/rep").mkdir(parents=True, exist_ok=True)
            (mod / "controller/admin/rep/vo/OaRepSaveReqVO.java").write_text(
                "public class OaRepSaveReqVO {\n"
                "  private Long id;\n"
                "  private LocalDateTime startTime;\n"
                "  private LocalDateTime endTime;\n"
                "  private String summary;\n"
                "  private String plan;\n"
                "  private List<WorkItem> workItems;\n"
                "  @AssertTrue(message = \"结束时间不能早于开始时间\")\n"
                "  public boolean isTimeRangeValid() { return startTime == null || endTime == null || !startTime.isAfter(endTime); }\n"
                "  @AssertTrue(message = \"文字或明细至少填一项\")\n"
                "  public boolean isContentValid() { return StrUtil.isNotBlank(summary) || StrUtil.isNotBlank(plan) || CollUtil.isNotEmpty(workItems); }\n"
                "  public static class WorkItem { private String content; }\n"
                "}\n",
                encoding="utf-8",
            )
            (mod / "controller/admin/rep/vo/OaScalarPairSaveReqVO.java").write_text(
                "public class OaScalarPairSaveReqVO {\n"
                "  private Long id;\n"
                "  private String summary;\n"
                "  private String plan;\n"
                "  @AssertTrue(message = \"请至少填写总结或计划\")\n"
                "  public boolean isScalarValid() { return StrUtil.isNotBlank(summary) || StrUtil.isNotBlank(plan); }\n"
                "}\n",
                encoding="utf-8",
            )
            (mod / "service/rep").mkdir(parents=True, exist_ok=True)
            (mod / "service/rep/OaRepServiceImpl.java").write_text(
                "public class OaRepServiceImpl implements OaRepService {\n"
                "  private OaRepMapper mapper;\n"
                "  public Long createRep(OaRepSaveReqVO reqVO) { mapper.insert(null); return 1L; }\n"
                "  public Long createPair(OaScalarPairSaveReqVO reqVO) { mapper.insert(null); return 1L; }\n"
                "}\n",
                encoding="utf-8",
            )
            (mod / "controller/admin/rep/OaRepController.java").write_text(
                "package p;\n@RequestMapping(\"/oa/rep\") @RestController public class OaRepController {\n"
                "  private OaRepService oaRepService;\n"
                "  @PostMapping(\"/create\") public CommonResult<Long> create(@RequestBody OaRepSaveReqVO reqVO) { return success(oaRepService.createRep(reqVO)); }\n"
                "}\n",
                encoding="utf-8",
            )
            (mod / "controller/admin/rep/OaScalarPairController.java").write_text(
                "package p;\n@RequestMapping(\"/oa/scalarpair\") @RestController public class OaScalarPairController {\n"
                "  private OaRepService oaRepService;\n"
                "  @PostMapping(\"/create\") public CommonResult<Long> create(@RequestBody OaScalarPairSaveReqVO reqVO) { return success(oaRepService.createPair(reqVO)); }\n"
                "}\n",
                encoding="utf-8",
            )
            docs = {
                "paths": {
                    "/admin-api/oa/rep/get": {"get": {"responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/RepResp"}}}}}}},
                    "/admin-api/oa/rep/create": {
                        "post": {
                            "tags": ["管理后台 - 汇报"],
                            "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/OaRepSaveReqVO"}}}},
                            "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultLong"}}}}},
                        }
                    },
                    "/admin-api/oa/scalarpair/get": {"get": {"responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/PairResp"}}}}}}},
                    "/admin-api/oa/scalarpair/create": {
                        "post": {
                            "tags": ["管理后台 - 二选一"],
                            "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/OaScalarPairSaveReqVO"}}}},
                            "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultLong"}}}}},
                        }
                    },
                },
                "components": {
                    "schemas": {
                        "CommonResultLong": {"type": "object", "properties": {"code": {"type": "integer"}, "data": {"type": "integer"}}},
                        "WorkItem": {"type": "object", "properties": {"content": {"type": "string"}}},
                        "OaRepSaveReqVO": {"type": "object", "properties": {
                            "startTime": {"type": "integer"}, "endTime": {"type": "integer"},
                            "summary": {"type": "string"}, "plan": {"type": "string"},
                            "workItems": {"type": "array", "items": {"$ref": "#/components/schemas/WorkItem"}},
                            "timeRangeValid": {"type": "boolean"}, "contentValid": {"type": "boolean"},
                        }},
                        "RepResp": {"type": "object", "properties": {"data": {"type": "object", "properties": {
                            "id": {"type": "integer"}, "startTime": {"type": "integer"}, "endTime": {"type": "integer"},
                            "summary": {"type": "string"}, "plan": {"type": "string"},
                            "workItems": {"type": "array", "items": {"$ref": "#/components/schemas/WorkItem"}},
                        }}}},
                        "OaScalarPairSaveReqVO": {"type": "object", "properties": {
                            "summary": {"type": "string"}, "plan": {"type": "string"}, "scalarValid": {"type": "boolean"},
                        }},
                        "PairResp": {"type": "object", "properties": {"data": {"type": "object", "properties": {
                            "id": {"type": "integer"}, "summary": {"type": "string"}, "plan": {"type": "string"},
                        }}}},
                    }
                },
            }
            src = YudaoSource(troot, release="v-w0-vr")
            port = YudaoConventionWritePort(FakeYudaoClient(), FakeGoalData(docs, source=src))
            rep = port.create_specs()["oa/rep"]
            self.assertIsNone(rep.resolve_field("timeRangeValid"))
            self.assertIsNone(rep.resolve_field("contentValid"))
            self.assertEqual([r.kind for r in rep.validation_rules], ["date_order"])
            self.assertEqual(rep.validation_rules[0].fields, ("startTime", "endTime"))
            from web_operation_agent.business.convention_writes import evaluate_validation_rules
            self.assertEqual(
                evaluate_validation_rules(rep.validation_rules, {"startTime": 1000, "endTime": 2000}, rep.resolve_field),
                [],
            )
            self.assertTrue(
                evaluate_validation_rules(rep.validation_rules, {"startTime": 3000, "endTime": 2000}, rep.resolve_field)
            )
            pair = port.create_specs()["oa/scalarpair"]
            self.assertEqual([r.kind for r in pair.validation_rules], ["at_least_one"])
            entries = build_yudao_write_directory(docs=docs, source=src, ui=None)
            rep_entry = next(e for e in entries if e["entity"] == "oa/rep" and e["kind"] == "compiled_create")
            line = format_write_entry_line(rep_entry)
            self.assertIn("校验:", line)
            self.assertIn("结束时间不能早于开始时间", line)

    def test_w0_tree_cell_values_tree_ref_lookup_and_area_variants(self):
        from web_operation_agent_yudao.executor.actor_knowledge import _cell_values
        from web_operation_agent.business.convention_writes import ConventionFieldSpec

        tree_rows = [
            {
                "id": 10,
                "name": "总部",
                "parentId": 0,
                "children": [
                    {"id": 20, "name": "华东", "parentId": 10},
                ],
            },
            {
                "id": 30,
                "name": "分部",
                "parentId": 0,
                "children": [
                    {"id": 40, "name": "华东", "parentId": 30},
                ],
            },
        ]
        cands, _bound = _cell_values(tree_rows, entity_slug="mes/md-workshop")
        vals = {v for _k, v in cands}
        self.assertIn("总部/华东", vals)
        self.assertIn("分部/华东", vals)

        class TreeRefClient(FakeYudaoClient):
            def get(self, path: str, **params):
                if path == "mes/md-workshop/tree":
                    return tree_rows
                return super().get(path, **params)

        with tempfile.TemporaryDirectory() as tmp:
            troot = Path(tmp)
            _write_synthetic_release(troot)
            docs = {
                "paths": {
                    "/admin-api/mes/md-workshop/tree": {"get": {"responses": {"200": {"content": {"*/*": {"schema": {"type": "array"}}}}}}},
                },
                "components": {"schemas": {}},
            }
            port = YudaoConventionWritePort(TreeRefClient(), FakeGoalData(docs, source=YudaoSource(troot, release="v-w0-tree")))
            rid, lbl, _b = port._resolve_single_ref("mes/md-workshop", "分部/华东")
            self.assertEqual(rid, 40)
            self.assertEqual(lbl, "华东")
            area_field = ConventionFieldSpec(name="areaId", kind="integer", label="区域", reference_entity="system/area")
            variants = port.reference_provenance_variants(area_field, "浙江省/杭州市")
            self.assertIn("浙江", variants)
            self.assertIn("浙江省", variants)
            self.assertIn("杭州市", variants)

    def test_w0_r2_salary_id_volatile_resolve_target_and_project_ref(self):
        class W0R2Client(FakeYudaoClient):
            tenant = "1"

            def __init__(self):
                super().__init__()
                self.next_sal_pk = 900

            def get(self, path: str, **params):
                if path == "hrm/employee/page":
                    return {"list": [{"id": 63, "name": "于振宁"}]}
                if path == "hrm/salary/employee-info/page":
                    return {"list": [{"id": self.next_sal_pk, "employeeId": 63, "employeeName": "于振宁"}]}
                if path == "hrm/salary/employee-info/get":
                    return {
                        "id": self.next_sal_pk,
                        "employeeId": int(params["employeeId"]),
                        "employeeName": "于振宁",
                        "salaryOptions": [{"code": 10101, "name": "基本工资", "value": 8000}],
                    }
                if path == "fms/config/account-set/simple-list":
                    return [{"id": 7, "name": "主账套"}]
                if path == "fms/config/finance-indicator/list":
                    assert params.get("accountSetId") == 7
                    return [{"id": 11, "accountSetId": 7, "name": "现金净额", "code": "cash"}]
                if path == "fms/config/finance-indicator/get":
                    return {"id": int(params["id"]), "accountSetId": 7, "name": "现金净额", "code": "cash"}
                if path == "oa/task/published-page":
                    return {"list": [{"id": 21, "title": "盘点清单"}]}
                if path == "oa/task/received-page":
                    return {"list": []}
                if path == "oa/task/get":
                    return {"id": 21, "title": "盘点清单"}
                if path == "product/property/value/page":
                    st = params.get("status")
                    if st == 0:
                        return {"list": [{"id": 31, "name": "红色", "status": 0}]}
                    return {"list": []}
                if path == "product/property/value/get":
                    return {"id": 31, "name": "红色", "status": 0}
                if path == "mes/qc/defect-record/get":
                    return {"id": 1, "name": "表面划伤", "qcType": 1, "qcId": 10}
                if path == "pms/pm/project/page":
                    return {"list": [{"id": 5, "name": "研发项目A"}]}
                if path == "pms/pm/work-item/page":
                    if params.get("projectId") == 5:
                        return {"list": [{"id": 88, "name": "登录联调"}]}
                    return {"list": []}
                return super().get(path, **params)

            def write_once(self, method: str, path: str, *, body: dict, params=None, operation: str = "", expect_result: str = ""):
                if path == "hrm/salary/employee-info/update":
                    self.writes.append((method, path, copy.deepcopy(body)))
                    self.next_sal_pk += 1
                    return 701
                return True

        with tempfile.TemporaryDirectory() as tmp:
            troot = Path(tmp)
            _write_synthetic_release(troot)
            hrm_ctrl = troot / "server/yudao-module-hrm/src/main/java/cn/iocoder/yudao/module/hrm/controller/admin/salary"
            hrm_svc = troot / "server/yudao-module-hrm/src/main/java/cn/iocoder/yudao/module/hrm/service/salary"
            hrm_ctrl.mkdir(parents=True, exist_ok=True)
            hrm_svc.mkdir(parents=True, exist_ok=True)
            (hrm_svc / "HrmSalaryEmployeeInfoServiceImpl.java").write_text(
                "public class HrmSalaryEmployeeInfoServiceImpl { public Long updateEmployeeSalary(HrmSalReq req) { changeRecordMapper.insert(null); return 701L; } }\n",
                encoding="utf-8",
            )
            docs = {
                "paths": {
                    "/admin-api/hrm/salary/employee-info/page": {"get": {"responses": {"200": {"content": {"*/*": {"schema": {"type": "object"}}}}}}},
                    "/admin-api/hrm/salary/employee-info/get": {"get": {"parameters": [{"name": "employeeId", "in": "query", "required": True, "schema": {"type": "integer"}}], "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/SalGet"}}}}}}},
                    "/admin-api/hrm/salary/employee-info/update": {"put": {"tags": ["员工薪资"], "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/SalReq"}}}}, "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultLong"}}}}}}},
                    "/admin-api/hrm/salary/change-record/get": {"get": {"parameters": [{"name": "id", "in": "query", "required": True, "schema": {"type": "integer"}}], "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/ChgGet"}}}}}}},
                    "/admin-api/fms/config/account-set/simple-list": {"get": {"responses": {"200": {"content": {"*/*": {"schema": {"type": "array"}}}}}}},
                    "/admin-api/fms/config/finance-indicator/list": {"get": {"parameters": [{"name": "accountSetId", "in": "query", "required": True, "schema": {"type": "integer"}}], "responses": {"200": {"content": {"*/*": {"schema": {"type": "array"}}}}}}},
                    "/admin-api/fms/config/finance-indicator/get": {"get": {"parameters": [{"name": "accountSetId", "in": "query", "required": True, "schema": {"type": "integer"}}, {"name": "id", "in": "query", "required": True, "schema": {"type": "integer"}}], "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/NamedGet"}}}}}}},
                    "/admin-api/fms/config/finance-indicator/update": {"put": {"tags": ["财务指标"], "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/NamedUpd"}}}}, "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultBoolean"}}}}}}},
                    "/admin-api/oa/task/published-page": {"get": {"parameters": [], "responses": {"200": {"content": {"*/*": {"schema": {"type": "object"}}}}}}},
                    "/admin-api/oa/task/received-page": {"get": {"parameters": [], "responses": {"200": {"content": {"*/*": {"schema": {"type": "object"}}}}}}},
                    "/admin-api/oa/task/get": {"get": {"parameters": [{"name": "id", "in": "query", "required": True, "schema": {"type": "integer"}}], "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/NamedGet"}}}}}}},
                    "/admin-api/oa/task/update": {"put": {"tags": ["OA任务"], "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/NamedUpd"}}}}, "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultBoolean"}}}}}}},
                    "/admin-api/product/property/value/page": {"get": {"parameters": [{"name": "status", "in": "query", "required": True, "schema": {"type": "integer"}}], "responses": {"200": {"content": {"*/*": {"schema": {"type": "object"}}}}}}},
                    "/admin-api/product/property/value/get": {"get": {"parameters": [{"name": "id", "in": "query", "required": True, "schema": {"type": "integer"}}], "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/NamedGet"}}}}}}},
                    "/admin-api/product/property/value/update": {"put": {"tags": ["属性值"], "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/NamedUpd"}}}}, "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultBoolean"}}}}}}},
                    "/admin-api/mes/qc/defect-record/page": {"get": {"parameters": [{"name": "qcType", "in": "query", "required": True, "schema": {"type": "integer"}}, {"name": "qcId", "in": "query", "required": True, "schema": {"type": "integer"}}], "responses": {"200": {"content": {"*/*": {"schema": {"type": "object"}}}}}}},
                    "/admin-api/mes/qc/defect-record/get": {"get": {"parameters": [{"name": "id", "in": "query", "required": True, "schema": {"type": "integer"}}], "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/NamedGet"}}}}}}},
                    "/admin-api/mes/qc/defect-record/update": {"put": {"tags": ["缺陷记录"], "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/NamedUpd"}}}}, "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultBoolean"}}}}}}},
                    "/admin-api/pms/pm/project/page": {"get": {"parameters": [], "responses": {"200": {"content": {"*/*": {"schema": {"type": "object"}}}}}}},
                    "/admin-api/pms/pm/work-item/page": {"get": {"parameters": [{"name": "projectId", "in": "query", "required": True, "schema": {"type": "integer"}}], "responses": {"200": {"content": {"*/*": {"schema": {"type": "object"}}}}}}},
                },
                "components": {
                    "schemas": {
                        "CommonResultBoolean": {"type": "object", "properties": {"code": {"type": "integer"}, "data": {"type": "boolean"}}},
                        "CommonResultLong": {"type": "object", "properties": {"code": {"type": "integer"}, "data": {"type": "integer"}}},
                        "OptItem": {"type": "object", "properties": {"code": {"type": "integer"}, "name": {"type": "string"}, "value": {"type": "number"}}},
                        "SalReq": {"type": "object", "required": ["employeeId"], "properties": {"employeeId": {"type": "integer"}, "salaryOptions": {"type": "array", "items": {"$ref": "#/components/schemas/OptItem"}}}},
                        "SalGet": {"type": "object", "properties": {"data": {"type": "object", "properties": {"id": {"type": "integer"}, "employeeId": {"type": "integer"}, "employeeName": {"type": "string"}, "salaryOptions": {"type": "array", "items": {"$ref": "#/components/schemas/OptItem"}}}}}},
                        "ChgGet": {"type": "object", "properties": {"data": {"type": "object", "properties": {"id": {"type": "integer"}, "employeeId": {"type": "integer"}}}}},
                        "NamedUpd": {"type": "object", "required": ["id"], "properties": {"id": {"type": "integer"}, "name": {"type": "string"}}},
                        "NamedGet": {"type": "object", "properties": {"data": {"type": "object", "properties": {"id": {"type": "integer"}, "name": {"type": "string"}, "title": {"type": "string"}}}}},
                    }
                },
            }
            port = YudaoConventionWritePort(W0R2Client(), FakeGoalData(docs, source=YudaoSource(troot, release="v-w0-r2")))
            sal_spec = port.aggregate_update_specs()["hrm/salary/employee-info"]
            self.assertIn("id", sal_spec.volatile_fields)
            # Preservation snapshot check ignores changed internal PK `id` on employee-info
            from web_operation_agent.business.compiled_writes import verify_preservation_snapshot
            from web_operation_agent.business.errors import BusinessToolReferenceError
            before_sal = port.read_record("hrm/salary/employee-info", 63, spec=sal_spec)
            after_sal = port.read_record("hrm/salary/employee-info", 63, spec=sal_spec)
            after_sal["id"] = before_sal["id"] + 1
            self.assertEqual(
                verify_preservation_snapshot(
                    before_sal,
                    after_sal,
                    volatile=sal_spec.volatile_fields,
                    ignore=frozenset({sal_spec.id_field}) | sal_spec.server_computed_fields,
                ),
                [],
            )

            # resolve_target across accountSetId /list, /published-page, status-required /page, and candidate-ref GET fallback
            dummy_spec = NS(id_field="id", label="对象", name_fields=("name", "title"), composite_id_fields=())
            self.assertEqual(port.resolve_target("fms/config/finance-indicator", "现金净额（ID=11）", spec=dummy_spec)["id"], 11)
            self.assertEqual(port.resolve_target("oa/task", "盘点清单（ID=21）", spec=dummy_spec)["id"], 21)
            self.assertEqual(port.resolve_target("product/property/value", "红色（ID=31）", spec=dummy_spec)["id"], 31)
            self.assertEqual(port.resolve_target("mes/qc/defect-record", "表面划伤（ID=1）", spec=dummy_spec)["id"], 1)
            with self.assertRaises(BusinessToolReferenceError):
                port.resolve_target("mes/qc/defect-record", "错误名称（ID=1）", spec=dummy_spec)
            with self.assertRaises(BusinessToolRequestError):
                port.resolve_target("mes/qc/defect-record", "1", spec=dummy_spec)

            # _list_ref_rows fans out across pms/pm/project/page when reference endpoint requires projectId
            _, _, wi_rows, _ = port._list_ref_rows("pms/pm/work-item")
            self.assertEqual([r["id"] for r in wi_rows], [88])

    def test_w0_r3_child_derived_volatile_write_only_transform_and_project_refused_fallback(self):
        from web_operation_agent.business.errors import BusinessToolRequestError
        from web_operation_agent_yudao.reads.client import YudaoReadRefused

        class R3Client(FakeYudaoClient):
            tenant = "1"

            def get(self, path: str, **params):
                if path == "pms/pm/project/page":
                    return {"list": [{"id": 9, "name": "核心项目"}]}
                if path == "pms/pm/work-item/page":
                    if "projectId" not in params:
                        raise YudaoReadRefused("项目编号不能为空", code=400)
                    return {"list": [{"id": 91, "name": "子工作项"}]} if params["projectId"] == 9 else {"list": []}
                return super().get(path, **params)

        with tempfile.TemporaryDirectory() as tmp:
            troot = Path(tmp)
            _write_synthetic_release(troot)
            oa_ctrl = troot / "server/yudao-module-oa/src/main/java/cn/iocoder/yudao/module/oa/controller/admin/task/vo"
            oa_svc = troot / "server/yudao-module-oa/src/main/java/cn/iocoder/yudao/module/oa/service/task"
            fms_ctrl = troot / "server/yudao-module-fms/src/main/java/cn/iocoder/yudao/module/fms/controller/admin/config"
            fms_svc = troot / "server/yudao-module-fms/src/main/java/cn/iocoder/yudao/module/fms/service/config"
            for d in (oa_ctrl, oa_svc, fms_ctrl, fms_svc):
                d.mkdir(parents=True, exist_ok=True)
            fms_vo = fms_ctrl / "vo"
            fms_do = troot / "server/yudao-module-fms/src/main/java/cn/iocoder/yudao/module/fms/dal/dataobject/config"
            oa_vo = oa_ctrl / "vo"
            for d in (fms_vo, fms_do, oa_vo):
                d.mkdir(parents=True, exist_ok=True)
            (oa_svc / "OaTaskService.java").write_text(
                "public interface OaTaskService { void updateTask(OaTaskSaveReqVO reqVO); }\n",
                encoding="utf-8",
            )
            (oa_svc / "OaTaskServiceImpl.java").write_text(
                "public class OaTaskServiceImpl implements OaTaskService {\n"
                "  private OaTaskMapper taskMapper;\n"
                "  private OaTaskReceiverMapper taskReceiverMapper;\n"
                "  public void updateTask(OaTaskSaveReqVO reqVO) {\n"
                "    taskMapper.updateById(BeanUtils.toBean(reqVO, OaTaskDO.class));\n"
                "    List<List<Long>> diff = diffList(oldIds, reqVO.getReceiverUserIds(), ObjUtil::equal);\n"
                "    if (CollUtil.isNotEmpty(diff.get(2))) {\n"
                "      taskReceiverMapper.deleteByTaskIdAndUserIds(reqVO.getId(), diff.get(2));\n"
                "    }\n"
                "    taskReceiverMapper.insertBatch(null);\n"
                "  }\n"
                "}\n",
                encoding="utf-8",
            )
            (oa_ctrl / "OaTaskController.java").write_text(
                '@RequestMapping("/oa/task")\n'
                "public class OaTaskController {\n"
                "  private OaTaskService taskService;\n"
                '  @PutMapping("/update") public CommonResult<Boolean> update(@RequestBody OaTaskSaveReqVO reqVO) { taskService.updateTask(reqVO); return success(true); }\n'
                "}\n",
                encoding="utf-8",
            )
            (fms_do / "FmsFinanceIndicatorDO.java").write_text(
                '@TableName("fms_finance_indicator")\n'
                "public class FmsFinanceIndicatorDO { private Long id; private String name; private String formula; }\n",
                encoding="utf-8",
            )
            (fms_vo / "FmsFinReqVO.java").write_text(
                "public class FmsFinReqVO { private String name; private String formula; }\n",
                encoding="utf-8",
            )
            (fms_svc / "FmsFinanceIndicatorService.java").write_text(
                "public interface FmsFinanceIndicatorService { Long createFinanceIndicator(FmsFinReqVO reqVO); }\n",
                encoding="utf-8",
            )
            (fms_svc / "FmsFinanceIndicatorServiceImpl.java").write_text(
                "public class FmsFinanceIndicatorServiceImpl implements FmsFinanceIndicatorService {\n"
                "  private FmsFinanceIndicatorMapper indicatorMapper;\n"
                "  private String normalizeFormula(String f) { return f; }\n"
                "  private String bindFormula(String f) { return f; }\n"
                "  public Long createFinanceIndicator(FmsFinReqVO reqVO) {\n"
                "    FmsFinanceIndicatorDO entity = BeanUtils.toBean(reqVO, FmsFinanceIndicatorDO.class).setId(null)\n"
                "      .setFormula(bindFormula(normalizeFormula(reqVO.getFormula())));\n"
                "    indicatorMapper.insert(entity);\n"
                "    return entity.getId();\n"
                "  }\n"
                "}\n",
                encoding="utf-8",
            )
            (fms_ctrl / "FmsFinanceIndicatorController.java").write_text(
                '@RequestMapping("/fms/config/finance-indicator")\n'
                "public class FmsFinanceIndicatorController {\n"
                "  private FmsFinanceIndicatorService indicatorService;\n"
                '  @PostMapping("/create") public CommonResult<Long> create(@RequestBody FmsFinReqVO reqVO) { return success(indicatorService.createFinanceIndicator(reqVO)); }\n'
                "}\n",
                encoding="utf-8",
            )
            docs = {
                "paths": {
                    "/admin-api/oa/task/get": {"get": {"parameters": [{"name": "id", "in": "query", "required": True, "schema": {"type": "integer"}}], "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/OaResp"}}}}}}},
                    "/admin-api/oa/task/update": {"put": {"tags": ["OA任务"], "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/OaReq"}}}}, "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultBoolean"}}}}}}},
                    "/admin-api/fms/config/finance-indicator/get": {"get": {"parameters": [{"name": "id", "in": "query", "required": True, "schema": {"type": "integer"}}], "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/FinResp"}}}}}}},
                    "/admin-api/fms/config/finance-indicator/create": {"post": {"tags": ["财务指标"], "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/FinReq"}}}}, "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultLong"}}}}}}},
                    "/admin-api/pms/pm/project/page": {"get": {"parameters": [], "responses": {"200": {"content": {"*/*": {"schema": {"type": "object"}}}}}}},
                    "/admin-api/pms/pm/work-item/page": {"get": {"parameters": [{"name": "projectId", "in": "query", "required": False, "schema": {"type": "integer"}}], "responses": {"200": {"content": {"*/*": {"schema": {"type": "object"}}}}}}},
                },
                "components": {
                    "schemas": {
                        "CommonResultBoolean": {"type": "object", "properties": {"code": {"type": "integer"}, "data": {"type": "boolean"}}},
                        "CommonResultLong": {"type": "object", "properties": {"code": {"type": "integer"}, "data": {"type": "integer"}}},
                        "OaRec": {"type": "object", "properties": {"userId": {"type": "integer"}}},
                        "OaReq": {"type": "object", "required": ["id", "title"], "properties": {"id": {"type": "integer"}, "title": {"type": "string"}, "receiverUserIds": {"type": "array", "items": {"type": "integer"}}}},
                        "OaResp": {"type": "object", "properties": {"data": {"type": "object", "properties": {"id": {"type": "integer"}, "title": {"type": "string"}, "receiverStatus": {"type": "integer"}, "receivers": {"type": "array", "items": {"$ref": "#/components/schemas/OaRec"}}}}}},
                        "FinReq": {"type": "object", "required": ["name", "formula"], "properties": {"name": {"type": "string"}, "formula": {"type": "string"}}},
                        "FinResp": {"type": "object", "properties": {"data": {"type": "object", "properties": {"id": {"type": "integer"}, "name": {"type": "string"}, "formula": {"type": "string"}}}}},
                    }
                },
            }
            port = YudaoConventionWritePort(R3Client(), FakeGoalData(docs, source=YudaoSource(troot, release="v-w0-r3")))
            oa_upd = port.update_specs()["oa/task"]
            self.assertIn("receiverStatus", oa_upd.volatile_fields)
            self.assertNotIn("title", oa_upd.volatile_fields)

            fin_create = port.create_specs()["fms/config/finance-indicator"]
            self.assertIn("formula", fin_create.write_only_fields)
            self.assertTrue(fin_create.resolve_field("formula").required)

            _, _, wi_rows, _ = port._list_ref_rows("pms/pm/work-item")
            self.assertEqual([r["id"] for r in wi_rows], [91])


if __name__ == "__main__":
    unittest.main()
