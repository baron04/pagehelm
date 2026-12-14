"""Yudao convention write compiler, exclusion, volatile, and cache tests."""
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


class ConventionCompilerTests(ConventionWriteTestCase):
    def test_compiler_filters_non_flat_and_extracts_vue_scales_and_dicts(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = _write_synthetic_release(Path(tmp))
            data = FakeGoalData(_synthetic_openapi(), source=source)
            port = YudaoConventionWritePort(FakeYudaoClient(), data)
            updates = port.update_specs()
            statuses = port.status_specs()

            # Flat 1:1 entities included; CommonResultLong and object-array entities excluded
            self.assertIn("promotion/coupon-template", updates)
            self.assertIn("hrm/employee", updates)
            self.assertNotIn("hrm/salary/employee-info", updates)
            self.assertNotIn("erp/purchase-in", updates)

            coupon = updates["promotion/coupon-template"]
            # Secret field apiSecret stripped automatically
            self.assertIsNone(coupon.resolve_field("apiSecret"))
            self.assertEqual(coupon.resolve_field("使用门槛").unit_scale, 100)
            self.assertEqual(coupon.resolve_field("discountPrice").unit_scale, 100)
            self.assertEqual(coupon.resolve_field("discountPercent").unit_scale, 10)

            emp = updates["hrm/employee"]
            self.assertEqual(emp.resolve_field("status").enum_type, "hrm_employee_status")
            self.assertEqual(emp.resolve_field("deptId").reference_entity, "system/dept")
            self.assertEqual(emp.resolve_field("entryTime").date_kind, "epoch_ms")

            # promotion/coupon-template status is owned by dedicated promotion_coupon_template_status
            self.assertNotIn("promotion/coupon-template", statuses)
            self.assertIn("product/spu", statuses)

    def test_java_update_semantics_excludes_conditional_cleanup_and_guards_immutable_and_nonnull(self):
        docs = _synthetic_openapi()
        docs["paths"]["/admin-api/mes/cal/plan/get"] = {
            "get": {"responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/EmpGet"}}}}}},
        }
        docs["paths"]["/admin-api/mes/cal/plan/update"] = {
            "put": {
                "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/EmpUpdateReq"}}}},
                "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultBoolean"}}}}},
            }
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_synthetic_release(root)
            java_dir = root / "server" / "yudao-module-hrm" / "src" / "main" / "java" / "synth"
            java_dir.mkdir(parents=True)
            (java_dir / "ErrorCodeConstants.java").write_text(
                'package synth;\npublic interface ErrorCodeConstants {\n'
                '  ErrorCode EMP_LOCKED = new ErrorCode(1001, "已有锁定关联，禁止修改");\n}\n',
                encoding="utf-8",
            )
            (java_dir / "HrmEmployeeController.java").write_text(
                'package synth;\n@RequestMapping("/hrm/employee")\npublic class HrmEmployeeController {\n'
                '  private HrmEmployeeService employeeService;\n'
                '  @PutMapping("/update")\n  public CommonResult<Boolean> updateEmployee(EmpUpdateReq req) {\n'
                '    employeeService.updateEmployee(req);\n    return success(true);\n  }\n}\n',
                encoding="utf-8",
            )
            (java_dir / "HrmEmployeeServiceImpl.java").write_text(
                'package synth;\npublic class HrmEmployeeServiceImpl implements HrmEmployeeService {\n'
                '  private HrmEmployeeMapper employeeMapper;\n'
                '  public void updateEmployee(EmpUpdateReq updateReqVO) {\n'
                '    updateReqVO.setMobile(null);\n'
                '    HrmEmployeeDO oldEmp = employeeMapper.selectById(updateReqVO.getId());\n'
                '    if (Objects.nonNull(oldEmp.getLockId())) {\n'
                '      throw exception(EMP_LOCKED);\n    }\n'
                '    employeeMapper.updateById(BeanUtils.toBean(updateReqVO, HrmEmployeeDO.class));\n  }\n}\n',
                encoding="utf-8",
            )
            (java_dir / "MesCalPlanController.java").write_text(
                'package synth;\n@RequestMapping("/mes/cal/plan")\npublic class MesCalPlanController {\n'
                '  private MesCalPlanService planService;\n'
                '  @PutMapping("/update")\n  public CommonResult<Boolean> updatePlan(EmpUpdateReq req) {\n'
                '    planService.updatePlan(req);\n    return success(true);\n  }\n}\n',
                encoding="utf-8",
            )
            (java_dir / "MesCalPlanServiceImpl.java").write_text(
                'package synth;\npublic class MesCalPlanServiceImpl implements MesCalPlanService {\n'
                '  private MesCalPlanMapper planMapper;\n'
                '  public void updatePlan(EmpUpdateReq updateReqVO) {\n'
                '    if (updateReqVO.getStatus() == 1) {\n      updateReqVO.setRemark(null);\n    }\n'
                '    planMapper.updateWithShiftFieldCleanup(updateReqVO);\n  }\n}\n',
                encoding="utf-8",
            )
            source = YudaoSource(root, release="v-synth-java")
            client = FakeYudaoClient()
            port = YudaoConventionWritePort(client, FakeGoalData(docs, source=source))
            updates = port.update_specs()
            self.assertNotIn("mes/cal/plan", updates)
            self.assertIn("hrm/employee", updates)

            tools = native_tools(client, FakeGoalData(docs, source=source))
            # Unconditional setMobile(null) refuses editing mobile before showing any card
            with self.assertRaises(BusinessToolRequestError):
                tools.prepare_mutation(
                    "update_record",
                    {"entity": "hrm/employee", "target": "周敏", "changes": [{"field": "mobile", "value": "13900000000"}]},
                    context=_ctx(),
                )
            # Editing remark still preserves mobile in payload
            spec = tools.prepare_mutation(
                "update_record",
                {"entity": "hrm/employee", "target": "周敏", "changes": [{"field": "remark", "value": "二批"}]},
                context=_ctx(),
            )
            self.assertEqual(spec.args["payload"]["mobile"], "13800000011")

            # Objects.nonNull(oldEmp.getLockId()) refuses locked record before card
            client.records[("hrm/employee", 11)]["lockId"] = 777
            with self.assertRaises(BusinessToolRequestError):
                tools.prepare_mutation(
                    "update_record",
                    {"entity": "hrm/employee", "target": "周敏", "changes": [{"field": "remark", "value": "三批"}]},
                    context=_ctx(),
                )

    def test_concurrent_warm_never_corrupts_compiled_write_ast(self):
        import threading
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_synthetic_release(root)
            docs = {
                "paths": {
                    "/admin-api/crm/receivable/get": {"get": {"responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/RGet"}}}}}}},
                    "/admin-api/crm/receivable/create": {"post": {"tags": ["管理后台 - 回款"], "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/RCreate"}}}}, "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultLong"}}}}}}},
                },
                "components": {"schemas": {
                    "CommonResultLong": {"type": "object", "properties": {"code": {"type": "integer"}, "data": {"type": "integer"}}},
                    "RCreate": {"type": "object", "required": ["price"], "properties": {"price": {"type": "number", "description": "金额"}}},
                    "RGet": {"type": "object", "properties": {"data": {"type": "object", "properties": {"id": {"type": "integer"}, "price": {"type": "number"}}}}},
                }},
            }
            source = YudaoSource(root, release="v-warm-race-1")
            ui_root = root / "ui" / "src"
            (ui_root / "views" / "crm" / "receivable").mkdir(parents=True, exist_ok=True)
            t = threading.Thread(target=source.warm)
            t.start()
            port = YudaoConventionWritePort(FakeYudaoClient(), FakeGoalData(docs, source=source))
            creates = port.create_specs()
            t.join(timeout=10)
            self.assertIn("crm/receivable", creates)

    def test_framework_enum_versioned_update_do_drop_and_relation_required_filters(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_synthetic_release(root)
            fw = root / "server" / "yudao-framework" / "yudao-common" / "src" / "main" / "java" / "pkg"
            fw.mkdir(parents=True, exist_ok=True)
            (fw / "CommonStatusEnum.java").write_text(
                'package pkg;\npublic enum CommonStatusEnum implements ArrayValuable<Integer> {\n'
                '  ENABLE(0, "开启"), DISABLE(1, "关闭");\n}\n',
                encoding="utf-8",
            )
            mod = root / "server" / "yudao-module-agg" / "src" / "main" / "java" / "pkg"
            for sub in ("dal/dataobject", "controller/vo", "controller", "service"):
                (mod / sub).mkdir(parents=True, exist_ok=True)
            (mod / "dal" / "dataobject" / "ProdCatDO.java").write_text(
                "package pkg;\npublic class ProdCatDO extends BaseDO { private Long id; private String name; }\n",
                encoding="utf-8",
            )
            (mod / "controller" / "vo" / "CatSaveReqVO.java").write_text(
                "package pkg;\npublic class CatSaveReqVO { private Long id; private String name; private String description; }\n",
                encoding="utf-8",
            )
            (mod / "controller" / "CatController.java").write_text(
                'package pkg;\n@RequestMapping("/product/category")\npublic class CatController {\n'
                '  private ProdCatService prodCatService;\n'
                '  @PutMapping("/update") public CommonResult<Boolean> u(@RequestBody CatSaveReqVO req) { prodCatService.updateCat(req); return success(true); }\n}\n',
                encoding="utf-8",
            )
            (mod / "service" / "ProdCatServiceImpl.java").write_text(
                "package pkg;\npublic class ProdCatServiceImpl implements ProdCatService {\n"
                "  private ProdCatMapper catMapper;\n"
                "  public void updateCat(CatSaveReqVO req) { ProdCatDO d = BeanUtils.toBean(req, ProdCatDO.class); catMapper.updateById(d); }\n}\n",
                encoding="utf-8",
            )
            (mod / "controller" / "vo" / "TmplReqVO.java").write_text(
                "package pkg;\npublic class TmplReqVO { private Long id; private String name; private java.util.List<Item> items;\n"
                "  public static class Item { private String name; }\n}\n",
                encoding="utf-8",
            )
            (mod / "controller" / "TmplController.java").write_text(
                'package pkg;\n@RequestMapping("/hrm/performance/assessment-template")\npublic class TmplController {\n'
                '  private TmplService tmplService;\n'
                '  @PutMapping("/update") public CommonResult<Boolean> u(@RequestBody TmplReqVO req) { tmplService.updateTmpl(req); return success(true); }\n}\n',
                encoding="utf-8",
            )
            (mod / "service" / "TmplServiceImpl.java").write_text(
                "package pkg;\npublic class TmplServiceImpl implements TmplService {\n"
                "  private TmplMapper tmplMapper;\n"
                "  public void updateTmpl(TmplReqVO req) { TmplDO d = BeanUtils.toBean(req, TmplDO.class).setId(null); tmplMapper.insert(d); }\n}\n",
                encoding="utf-8",
            )

            source = YudaoSource(root, release="v-step14-filters")
            self.assertEqual(source.enum_value_labels().get("CommonStatusEnum"), {"0": "开启", "1": "关闭"})
            docs = {
                "paths": {
                    "/admin-api/product/category/get": {"get": {"responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CatGet"}}}}}}},
                    "/admin-api/product/category/update": {"put": {"tags": ["分类"], "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/CatReq"}}}}, "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultBoolean"}}}}}}},
                    "/admin-api/hrm/performance/assessment-template/get": {"get": {"responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/TmplGet"}}}}}}},
                    "/admin-api/hrm/performance/assessment-template/update": {"put": {"tags": ["考核"], "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/TmplSchema"}}}}, "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultBoolean"}}}}}}},
                    "/admin-api/member/user/update-level": {"put": {"tags": ["会员"], "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/LvlReq"}}}}, "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultBoolean"}}}}}}},
                },
                "components": {"schemas": {
                    "CommonResultBoolean": {"type": "object", "properties": {"code": {"type": "integer"}, "data": {"type": "boolean"}}},
                    "CatReq": {"type": "object", "required": ["id", "name"], "properties": {"id": {"type": "integer"}, "name": {"type": "string"}, "description": {"type": "string"}}},
                    "CatGet": {"type": "object", "properties": {"data": {"type": "object", "properties": {"id": {"type": "integer"}, "name": {"type": "string"}, "description": {"type": "string"}}}}},
                    "TmplItem": {"type": "object", "properties": {"name": {"type": "string"}}},
                    "TmplSchema": {"type": "object", "required": ["id", "name"], "properties": {"id": {"type": "integer"}, "name": {"type": "string"}, "items": {"type": "array", "items": {"$ref": "#/components/schemas/TmplItem"}}}},
                    "TmplGet": {"type": "object", "properties": {"data": {"type": "object", "properties": {"id": {"type": "integer"}, "name": {"type": "string"}, "items": {"type": "array", "items": {"$ref": "#/components/schemas/TmplItem"}}}}}},
                    "LvlReq": {"type": "object", "required": ["id", "reason"], "properties": {"id": {"type": "integer"}, "levelId": {"type": "integer"}, "reason": {"type": "string"}}},
                }},
            }
            port = YudaoConventionWritePort(FakeYudaoClient(), FakeGoalData(docs, source=source))
            cat_spec = port.update_specs()["product/category"]
            self.assertIsNotNone(cat_spec.resolve_field("name"))
            self.assertIsNone(cat_spec.resolve_field("description"))
            self.assertNotIn("hrm/performance/assessment-template", port.aggregate_update_specs())
            self.assertNotIn("member/user", port.relation_specs())

    def test_step14_compiler_volatiles_workflow_guards_uuid_and_list_read_fallback(self):
        class RegClient:
            tenant = "1"

            def get(self, path: str, **params):
                if path == "hrm/salary/option/list":
                    return [{"id": 99, "name": "岗位补贴", "enabled": True}]
                if path == "bpm/model/list":
                    return [{"id": "3342b203-ce3a-11f1-b09f-2a95d9691e80", "name": "离职审批", "deploymentState": 1}]
                if path == "bpm/model/get":
                    return {"id": "3342b203-ce3a-11f1-b09f-2a95d9691e80", "name": "离职审批", "deploymentState": 1}
                if path == "product/spu/get-detail":
                    return {"id": 23, "name": "便携扩展坞", "price": 1000, "skus": [{"id": 23, "name": None, "price": 1000}]}
                if path == "ai/knowledge/document/page":
                    return {"list": [{"id": 77, "name": "研发手册"}]}
                if path == "ai/knowledge/segment/page" and params.get("documentId") == 77:
                    return {"list": [{"id": 701, "documentId": 77, "content": "分段A", "status": 0}]}
                if path == "ai/knowledge/segment/get" and str(params.get("id")) == "701":
                    return {"id": 701, "documentId": 77, "content": "分段A", "status": 0}
                raise AssertionError(f"unexpected GET {path} {params}")

        def _ok_resp(ref_name):
            return {"200": {"content": {"*/*": {"schema": {"properties": {"data": {"$ref": f"#/components/schemas/{ref_name}"}}}}}}}

        def _bool_resp():
            return {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultBoolean"}}}}}

        def _long_resp():
            return {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultLong"}}}}}

        def _json_req(props, req=()):
            return {"content": {"application/json": {"schema": {"properties": props, **({"required": list(req)} if req else {})}}}}

        docs = {
            "paths": {
                "/admin-api/hrm/salary/option/list": {"get": {"responses": {"200": {"content": {"*/*": {"schema": {"properties": {"data": {"type": "array", "items": {"$ref": "#/components/schemas/SalaryOpt"}}}}}}}}}},
                "/admin-api/hrm/salary/option/update-enabled": {"put": {"tags": ["薪资项"], "requestBody": _json_req({"id": {"type": "integer"}, "enabled": {"type": "boolean"}}, ("id", "enabled")), "responses": _bool_resp()}},
                "/admin-api/bpm/model/list": {"get": {}},
                "/admin-api/bpm/model/get": {"get": {"responses": _ok_resp("BpmModel")}},
                "/admin-api/bpm/model/update-state": {"put": {"tags": ["流程模型"], "requestBody": _json_req({"id": {"type": "string"}, "state": {"type": "integer"}}, ("id", "state")), "responses": _bool_resp()}},
                "/admin-api/trade/brokerage-user/get": {"get": {"responses": _ok_resp("BrokerageUser")}},
                "/admin-api/trade/brokerage-user/update-brokerage-enable": {"put": {"tags": ["分销用户"], "requestBody": _json_req({"id": {"type": "integer"}, "brokerageEnabled": {"type": "boolean"}}, ("id", "brokerageEnabled")), "responses": _bool_resp()}},
                "/admin-api/mes/md/item/get": {"get": {"responses": _ok_resp("MdItem")}},
                "/admin-api/mes/md/item/update": {"put": {"tags": ["物料"], "requestBody": _json_req({"id": {"type": "integer"}, "remark": {"type": "string"}, "minStock": {"type": "number"}, "maxStock": {"type": "number"}}), "responses": _bool_resp()}},
                "/admin-api/hrm/salary/change-template/get": {"get": {"responses": _ok_resp("ChangeTpl")}},
                "/admin-api/hrm/salary/change-template/update": {"put": {"tags": ["调薪模板"], "requestBody": _json_req({"id": {"type": "integer"}, "name": {"type": "string"}, "options": {"type": "array", "items": {"$ref": "#/components/schemas/ChangeOpt"}}}), "responses": _bool_resp()}},
                "/admin-api/product/spu/get-detail": {"get": {"responses": _ok_resp("SpuDetail")}},
                "/admin-api/product/spu/update": {"put": {"tags": ["商品"], "requestBody": _json_req({"id": {"type": "integer"}, "name": {"type": "string"}, "price": {"type": "integer"}, "marketPrice": {"type": "integer"}, "costPrice": {"type": "integer"}, "stock": {"type": "integer"}, "skus": {"type": "array", "items": {"$ref": "#/components/schemas/SkuItem"}}}), "responses": _bool_resp()}},
                "/admin-api/mes/dv/check-plan/get": {"get": {"responses": _ok_resp("DvPlan")}},
                "/admin-api/mes/dv/check-plan/create": {"post": {"tags": ["点检"], "requestBody": _json_req({"name": {"type": "string"}, "status": {"type": "integer"}}), "responses": _long_resp()}},
                "/admin-api/mes/wm/stocktaking-plan/get": {"get": {"responses": _ok_resp("WmPlan")}},
                "/admin-api/mes/wm/stocktaking-plan/create": {"post": {"tags": ["盘点"], "requestBody": _json_req({"name": {"type": "string"}, "status": {"type": "integer"}, "startTime": {"type": "string"}, "endTime": {"type": "string"}}), "responses": _long_resp()}},
                "/admin-api/ai/knowledge/get": {"get": {"responses": _ok_resp("AiKb")}},
                "/admin-api/ai/knowledge/create": {"post": {"tags": ["知识库"], "requestBody": _json_req({"name": {"type": "string"}, "embeddingModel": {"type": "string"}}), "responses": _long_resp()}},
                "/admin-api/wms/check-order/get": {"get": {"responses": _ok_resp("WmsCheck")}},
                "/admin-api/wms/check-order/update": {"put": {"tags": ["盘库"], "requestBody": _json_req({"id": {"type": "integer"}, "totalQuantity": {"type": "number"}, "totalPrice": {"type": "number"}, "details": {"type": "array", "items": {"$ref": "#/components/schemas/WmsDetail"}}}), "responses": _bool_resp()}},
                "/admin-api/oa/travel-reimbursement/get": {"get": {"responses": _ok_resp("OaTravelReimb")}},
                "/admin-api/oa/travel-reimbursement/update": {"put": {"tags": ["出差报销"], "requestBody": _json_req({"id": {"type": "integer"}, "days": {"type": "integer"}, "totalPrice": {"type": "number"}, "items": {"type": "array", "items": {"$ref": "#/components/schemas/ReimbItem"}}}), "responses": _bool_resp()}},
                "/admin-api/crm/contract/get": {"get": {"responses": _ok_resp("CrmContract")}},
                "/admin-api/crm/contract/update": {"put": {"tags": ["CRM合同"], "requestBody": _json_req({"id": {"type": "integer"}, "totalPrice": {"type": "number"}, "totalProductPrice": {"type": "number"}, "products": {"type": "array", "items": {"$ref": "#/components/schemas/CrmProd"}}}), "responses": _bool_resp()}},
                "/admin-api/ai/knowledge/document/page": {"get": {}},
                "/admin-api/ai/knowledge/segment/page": {"get": {"parameters": [{"name": "documentId", "in": "query", "required": True}]}},
                "/admin-api/ai/knowledge/segment/get": {"get": {"responses": _ok_resp("AiSeg")}},
                "/admin-api/ai/knowledge/segment/update-status": {"put": {"tags": ["知识分段"], "requestBody": _json_req({"id": {"type": "integer"}, "status": {"type": "integer"}}, ("id", "status")), "responses": _bool_resp()}},
                "/admin-api/system/menu/list-all-simple": {"get": {}},
            },
            "components": {"schemas": {
                "CommonResultBoolean": {"type": "object", "properties": {"code": {"type": "integer"}, "data": {"type": "boolean"}}},
                "CommonResultLong": {"type": "object", "properties": {"code": {"type": "integer"}, "data": {"type": "integer"}}},
                "SalaryOpt": {"type": "object", "properties": {"id": {"type": "integer"}, "name": {"type": "string"}, "enabled": {"type": "boolean"}}},
                "BpmModel": {"type": "object", "properties": {"id": {"type": "string"}, "name": {"type": "string"}, "deploymentState": {"type": "integer"}}},
                "BrokerageUser": {"type": "object", "properties": {"id": {"type": "integer"}, "nickname": {"type": "string"}, "brokerageEnabled": {"type": "boolean"}, "brokerageTime": {"type": "string"}}},
                "MdItem": {"type": "object", "properties": {"id": {"type": "integer"}, "remark": {"type": "string"}, "minStock": {"type": "number"}, "maxStock": {"type": "number"}}},
                "ChangeOpt": {"type": "object", "properties": {"code": {"type": "integer"}, "name": {"type": "string"}}},
                "ChangeTpl": {"type": "object", "properties": {"id": {"type": "integer"}, "name": {"type": "string"}, "options": {"type": "array", "items": {"$ref": "#/components/schemas/ChangeOpt"}}}},
                "SkuItem": {"type": "object", "properties": {"name": {"type": "string"}, "price": {"type": "integer"}}},
                "SpuDetail": {"type": "object", "properties": {"id": {"type": "integer"}, "name": {"type": "string"}, "price": {"type": "integer"}, "marketPrice": {"type": "integer"}, "costPrice": {"type": "integer"}, "stock": {"type": "integer"}, "skus": {"type": "array", "items": {"$ref": "#/components/schemas/SkuItem"}}}},
                "DvPlan": {"type": "object", "properties": {"id": {"type": "integer"}, "name": {"type": "string"}, "status": {"type": "integer"}}},
                "WmPlan": {"type": "object", "properties": {"id": {"type": "integer"}, "name": {"type": "string"}, "status": {"type": "integer"}, "startTime": {"type": "string"}, "endTime": {"type": "string"}}},
                "AiKb": {"type": "object", "properties": {"id": {"type": "integer"}, "name": {"type": "string"}, "embeddingModel": {"type": "string"}}},
                "WmsDetail": {"type": "object", "properties": {"quantity": {"type": "number"}}},
                "WmsCheck": {"type": "object", "properties": {"id": {"type": "integer"}, "totalQuantity": {"type": "number"}, "totalPrice": {"type": "number"}, "details": {"type": "array", "items": {"$ref": "#/components/schemas/WmsDetail"}}}},
                "ReimbItem": {"type": "object", "properties": {"price": {"type": "number"}}},
                "OaTravelReimb": {"type": "object", "properties": {"id": {"type": "integer"}, "days": {"type": "integer"}, "totalPrice": {"type": "number"}, "items": {"type": "array", "items": {"$ref": "#/components/schemas/ReimbItem"}}}},
                "CrmProd": {"type": "object", "properties": {"productId": {"type": "integer"}}},
                "CrmContract": {"type": "object", "properties": {"id": {"type": "integer"}, "totalPrice": {"type": "number"}, "totalProductPrice": {"type": "number"}, "products": {"type": "array", "items": {"$ref": "#/components/schemas/CrmProd"}}}},
                "AiSeg": {"type": "object", "properties": {"id": {"type": "integer"}, "content": {"type": "string"}, "status": {"type": "integer"}}},
            }},
        }
        port = YudaoConventionWritePort(RegClient(), NS(_documents=docs, _source=None, _ui=None))

        # 1. Bare read_record(spec=None) resolves list-backed status spec
        opt = port.read_record("hrm/salary/option", 99)
        self.assertEqual(opt["name"], "岗位补贴")

        # 2. UUID candidate suffix resolves bpm/model
        bpm_res = port.resolve_target("bpm/model", "离职审批（ID=3342b203-ce3a-11f1-b09f-2a95d9691e80）", spec=port.status_specs()["bpm/model"])
        self.assertEqual(bpm_res["id"], "3342b203-ce3a-11f1-b09f-2a95d9691e80")

        # 3. Workflow updatable refusals for erp/*, mes/dv/check-plan, mes/wm/stocktaking-plan
        with self.assertRaises(BusinessToolRequestError):
            port.check_record_updatable("erp/sale-order", {"id": 1, "status": 20})
        port.check_record_updatable("erp/sale-order", {"id": 2, "status": 10})
        with self.assertRaises(BusinessToolRequestError):
            port.check_record_updatable("mes/dv/check-plan", {"id": 1, "status": 1})
        port.check_record_updatable("mes/dv/check-plan", {"id": 1, "status": 0})
        with self.assertRaises(BusinessToolRequestError):
            port.check_record_updatable("mes/wm/stocktaking-plan", {"id": 1, "status": 0})
        port.check_record_updatable("mes/wm/stocktaking-plan", {"id": 1, "status": 1})

        # 4. system/menu ref endpoint typo fix & volatile / computed sets
        self.assertEqual(port._ref_endpoint_for("system/menu")[0], "system/menu/list-all-simple")
        self.assertIn("brokerageTime", port.status_specs()["trade/brokerage-user"].volatile_fields)
        self.assertEqual(port.update_specs()["mes/md/item"].volatile_fields & {"minStock", "maxStock"}, {"minStock", "maxStock"})
        self.assertIn("name", port.aggregate_update_specs()["hrm/salary/change-template"].collections[0].server_computed_fields)
        spu_agg = port.aggregate_update_specs()["product/spu"]
        self.assertEqual(spu_agg.server_computed_fields & {"price", "marketPrice", "costPrice", "stock"}, {"price", "marketPrice", "costPrice", "stock"})
        spu_rec = port.read_record("product/spu", 23, spec=spu_agg)
        self.assertEqual(spu_rec["skus"][0]["name"], "便携扩展坞")
        self.assertIn("status", port.create_specs()["mes/dv/check-plan"].server_computed_fields)
        self.assertTrue({"status", "startTime", "endTime"} <= port.create_specs()["mes/wm/stocktaking-plan"].server_computed_fields)
        self.assertIn("embeddingModel", port.create_specs()["ai/knowledge"].server_computed_fields)
        self.assertTrue({"totalQuantity", "totalPrice", "totalAmount"} <= port.aggregate_update_specs()["wms/check-order"].server_computed_fields)
        self.assertTrue({"days", "totalPrice", "invoiceCount"} <= port.aggregate_update_specs()["oa/travel-reimbursement"].server_computed_fields)
        self.assertTrue({"totalPrice", "totalProductPrice"} <= port.aggregate_update_specs()["crm/contract"].server_computed_fields)
        with self.assertRaises(BusinessToolRequestError):
            port.check_record_updatable("wms/receipt-order", {"id": 1, "status": 4})
        port.check_record_updatable("wms/receipt-order", {"id": 2, "status": 0})
        port.check_record_updatable("wms/item", {"id": 3, "status": 4})
        seg_rec = port.resolve_target("ai/knowledge/segment", "分段A（ID=701）", spec=port.status_specs()["ai/knowledge/segment"])
        self.assertEqual(seg_rec["id"], 701)

        # 5. Type-use annotated List<@NotNull(...) Item>, DO$Item inner class, and /controller/app/ ignore
        with tempfile.TemporaryDirectory() as tmp:
            troot = Path(tmp)
            oa_vo = troot / "server/yudao-module-oa/src/main/java/cn/iocoder/yudao/module/oa/controller/admin/reimbursement/vo"
            oa_do = troot / "server/yudao-module-oa/src/main/java/cn/iocoder/yudao/module/oa/dal/dataobject/reimbursement"
            oa_svc = troot / "server/yudao-module-oa/src/main/java/cn/iocoder/yudao/module/oa/service/reimbursement"
            oa_ctrl = oa_vo.parent
            spu_admin = troot / "server/yudao-module-mall/src/main/java/cn/iocoder/yudao/module/product/controller/admin/spu/vo"
            spu_app = troot / "server/yudao-module-mall/src/main/java/cn/iocoder/yudao/module/product/controller/app/spu/vo"
            spu_svc = troot / "server/yudao-module-mall/src/main/java/cn/iocoder/yudao/module/product/service/spu"
            for d in (oa_vo, oa_do, oa_svc, oa_ctrl, spu_admin, spu_app, spu_svc, spu_admin.parent, spu_app.parent):
                d.mkdir(parents=True, exist_ok=True)
            (oa_do / "OaReimbursementDO.java").write_text(
                "package cn.iocoder.yudao.module.oa.dal.dataobject.reimbursement;\n"
                "import java.math.BigDecimal; import java.util.List;\n"
                "public class OaReimbursementDO {\n"
                "  private Long id;\n"
                "  private List<Item> items;\n"
                "  public static class Item {\n"
                "    private Integer sort;\n"
                "    private BigDecimal price;\n"
                "  }\n"
                "}\n", encoding="utf-8",
            )
            (oa_vo / "OaReimbursementSaveReqVO.java").write_text(
                "package cn.iocoder.yudao.module.oa.controller.admin.reimbursement.vo;\n"
                "import java.math.BigDecimal; import java.util.List;\n"
                "public class OaReimbursementSaveReqVO {\n"
                "  private Long id;\n"
                "  private List<@NotNull(message = \"报销明细不能为空\") Item> items;\n"
                "  public static class Item {\n"
                "    private Integer sort;\n"
                "    private BigDecimal price;\n"
                "  }\n"
                "}\n", encoding="utf-8",
            )
            (oa_vo / "OaReimbursementRespVO.java").write_text(
                "package cn.iocoder.yudao.module.oa.controller.admin.reimbursement.vo;\n"
                "import cn.iocoder.yudao.module.oa.dal.dataobject.reimbursement.OaReimbursementDO;\n"
                "import java.util.List;\n"
                "public class OaReimbursementRespVO {\n"
                "  private Long id;\n"
                "  private List<OaReimbursementDO.Item> items;\n"
                "}\n", encoding="utf-8",
            )
            (oa_ctrl / "OaReimbursementController.java").write_text(
                "package cn.iocoder.yudao.module.oa.controller.admin.reimbursement;\n"
                "import cn.iocoder.yudao.module.oa.controller.admin.reimbursement.vo.*;\n"
                "@RequestMapping(\"/oa/reimbursement\")\n"
                "public class OaReimbursementController {\n"
                "  private OaReimbursementService reimbursementService;\n"
                "  @GetMapping(\"/get\") public CommonResult<OaReimbursementRespVO> get(@RequestParam(\"id\") Long id) { return reimbursementService.get(id); }\n"
                "  @PutMapping(\"/update\") public CommonResult<Boolean> update(@RequestBody OaReimbursementSaveReqVO reqVO) { return reimbursementService.update(reqVO); }\n"
                "}\n", encoding="utf-8",
            )
            (oa_svc / "OaReimbursementServiceImpl.java").write_text(
                "package cn.iocoder.yudao.module.oa.service.reimbursement;\n"
                "public class OaReimbursementServiceImpl {\n"
                "  public void update(OaReimbursementSaveReqVO reqVO) { mapper.updateById(reqVO); }\n"
                "}\n", encoding="utf-8",
            )
            spu_do = troot / "server/yudao-module-mall/src/main/java/cn/iocoder/yudao/module/product/dal/dataobject/spu"
            spu_do.mkdir(parents=True, exist_ok=True)
            (spu_do / "ProductSpuDO.java").write_text(
                "package cn.iocoder.yudao.module.product.dal.dataobject.spu;\n"
                "public class ProductSpuDO {\n  private Long id;\n  private String name;\n}\n", encoding="utf-8",
            )
            (spu_admin / "ProductSkuSaveReqVO.java").write_text(
                "package cn.iocoder.yudao.module.product.controller.admin.spu.vo;\n"
                "public class ProductSkuSaveReqVO {\n  private String name;\n  private Integer price;\n}\n", encoding="utf-8",
            )
            (spu_admin / "ProductSpuSaveReqVO.java").write_text(
                "package cn.iocoder.yudao.module.product.controller.admin.spu.vo;\n"
                "import java.util.List;\n"
                "public class ProductSpuSaveReqVO {\n  private Long id;\n  private String name;\n  private List<ProductSkuSaveReqVO> skus;\n}\n", encoding="utf-8",
            )
            (spu_admin / "ProductSkuRespVO.java").write_text(
                "package cn.iocoder.yudao.module.product.controller.admin.spu.vo;\n"
                "public class ProductSkuRespVO {\n  private Long id;\n  private String name;\n  private Integer price;\n}\n", encoding="utf-8",
            )
            (spu_admin / "ProductSpuRespVO.java").write_text(
                "package cn.iocoder.yudao.module.product.controller.admin.spu.vo;\n"
                "import java.util.List;\n"
                "public class ProductSpuRespVO {\n  private Long id;\n  private String name;\n  private List<ProductSkuRespVO> skus;\n}\n", encoding="utf-8",
            )
            (spu_app / "AppProductSpuDetailRespVO.java").write_text(
                "package cn.iocoder.yudao.module.product.controller.app.spu.vo;\n"
                "import java.util.List;\n"
                "public class AppProductSpuDetailRespVO {\n"
                "  private Long id;\n  private List<Sku> skus;\n"
                "  public static class Sku {\n    private Long id;\n    private Integer price;\n  }\n"
                "}\n", encoding="utf-8",
            )
            (spu_admin.parent / "ProductSpuController.java").write_text(
                "package cn.iocoder.yudao.module.product.controller.admin.spu;\n"
                "import cn.iocoder.yudao.module.product.controller.admin.spu.vo.*;\n"
                "@RequestMapping(\"/product/spu\")\n"
                "public class ProductSpuController {\n"
                "  private ProductSpuService spuService;\n"
                "  @GetMapping(\"/get-detail\") public CommonResult<ProductSpuRespVO> getDetail(@RequestParam(\"id\") Long id) { return spuService.get(id); }\n"
                "  @PutMapping(\"/update\") public CommonResult<Boolean> update(@RequestBody ProductSpuSaveReqVO reqVO) { return spuService.update(reqVO); }\n"
                "}\n", encoding="utf-8",
            )
            (spu_app.parent / "AppProductSpuController.java").write_text(
                "package cn.iocoder.yudao.module.product.controller.app.spu;\n"
                "import cn.iocoder.yudao.module.product.controller.app.spu.vo.*;\n"
                "@RequestMapping(\"/product/spu\")\n"
                "public class AppProductSpuController {\n"
                "  private ProductSpuService spuService;\n"
                "  @GetMapping(\"/get-detail\") public CommonResult<AppProductSpuDetailRespVO> getDetail(@RequestParam(\"id\") Long id) { return spuService.appGet(id); }\n"
                "}\n", encoding="utf-8",
            )
            (spu_svc / "ProductSpuServiceImpl.java").write_text(
                "package cn.iocoder.yudao.module.product.service.spu;\n"
                "public class ProductSpuServiceImpl {\n"
                "  public void update(ProductSpuSaveReqVO reqVO) { mapper.updateById(reqVO); }\n"
                "}\n", encoding="utf-8",
            )
            (spu_app.parent / "AppProductSpuController.java").write_text(
                "package cn.iocoder.yudao.module.product.controller.app.spu;\n"
                "import cn.iocoder.yudao.module.product.controller.app.spu.vo.*;\n"
                "@RequestMapping(\"/product/spu\")\n"
                "public class AppProductSpuController {\n"
                "  @GetMapping(\"/get-detail\") public CommonResult<AppProductSpuDetailRespVO> getDetail(@RequestParam(\"id\") Long id) { return svc.appGet(id); }\n"
                "}\n", encoding="utf-8",
            )
            ast_docs = {
                "paths": {
                    "/admin-api/oa/reimbursement/get": {"get": {"responses": _ok_resp("OaReimb")}},
                    "/admin-api/oa/reimbursement/update": {"put": {"tags": ["费用报销"], "requestBody": _json_req({"id": {"type": "integer"}, "items": {"type": "array", "items": {"$ref": "#/components/schemas/Item"}}}), "responses": _bool_resp()}},
                    "/admin-api/product/spu/get-detail": {"get": {"responses": _ok_resp("SpuDetail")}},
                    "/admin-api/product/spu/update": {"put": {"tags": ["商品"], "requestBody": _json_req({"id": {"type": "integer"}, "name": {"type": "string"}, "skus": {"type": "array", "items": {"$ref": "#/components/schemas/SkuItem"}}}), "responses": _bool_resp()}},
                },
                "components": {"schemas": {
                    "CommonResultBoolean": {"type": "object", "properties": {"code": {"type": "integer"}, "data": {"type": "boolean"}}},
                    "Item": {"type": "object", "properties": {"id": {"type": "integer"}, "sort": {"type": "integer"}}},
                    "OaReimb": {"type": "object", "properties": {"id": {"type": "integer"}, "items": {"type": "array", "items": {"$ref": "#/components/schemas/Item"}}}},
                    "SkuItem": {"type": "object", "properties": {"name": {"type": "string"}, "price": {"type": "integer"}}},
                    "SpuDetail": {"type": "object", "properties": {"id": {"type": "integer"}, "name": {"type": "string"}, "skus": {"type": "array", "items": {"$ref": "#/components/schemas/SkuItem"}}}},
                }},
            }
            ast_port = YudaoConventionWritePort(RegClient(), NS(_documents=ast_docs, _source=YudaoSource(troot, release="v-step14-ast"), _ui=None))
            reimb_agg = ast_port.aggregate_update_specs()["oa/reimbursement"]
            self.assertIn("price", [f.name for f in reimb_agg.collections[0].fields])
            spu_ast_agg = ast_port.aggregate_update_specs()["product/spu"]
            self.assertIn("name", [f.name for f in spu_ast_agg.collections[0].fields])
            self.assertIn("name", spu_ast_agg.collections[0].server_computed_fields)

    def test_warm_write_catalog_populates_cache_and_releases_source_lock(self):
        import threading
        from unittest.mock import patch
        from web_operation_agent_yudao.writes import convention_writes as cw
        from web_operation_agent_yudao.writes.convention_writes import warm_yudao_write_catalog
        from web_operation_agent_yudao.rules import compiled_write_source as cws

        with tempfile.TemporaryDirectory() as tmp:
            troot = Path(tmp)
            _write_synthetic_release(troot)
            mod = troot / "server" / "yudao-module-demo" / "src" / "main" / "java" / "cn" / "iocoder" / "yudao" / "module" / "demo"
            for sub in ("controller", "controller/vo", "dal/dataobject", "service"):
                (mod / sub).mkdir(parents=True, exist_ok=True)
            (mod / "dal" / "dataobject" / "ItemDO.java").write_text(
                "package cn.iocoder.yudao.module.demo.dal.dataobject;\n"
                "public class ItemDO { private Long id; private String name; }\n",
                encoding="utf-8",
            )
            (mod / "controller" / "vo" / "ItemSaveReqVO.java").write_text(
                "package cn.iocoder.yudao.module.demo.controller.vo;\n"
                "public class ItemSaveReqVO { private Long id; private String name; }\n",
                encoding="utf-8",
            )
            (mod / "controller" / "ItemController.java").write_text(
                "package cn.iocoder.yudao.module.demo.controller;\n"
                "import cn.iocoder.yudao.module.demo.controller.vo.*;\n"
                '@RequestMapping("/demo/item")\n'
                "public class ItemController {\n"
                "  private ItemService itemService;\n"
                '  @PostMapping("/create") public CommonResult<Long> create(@RequestBody ItemSaveReqVO req) { return success(itemService.createItem(req)); }\n'
                '  @PutMapping("/update") public CommonResult<Boolean> update(@RequestBody ItemSaveReqVO req) { itemService.updateItem(req); return success(true); }\n'
                "}\n",
                encoding="utf-8",
            )
            (mod / "service" / "ItemServiceImpl.java").write_text(
                "package cn.iocoder.yudao.module.demo.service;\n"
                "public class ItemServiceImpl implements ItemService {\n"
                "  private ItemMapper itemMapper;\n"
                "  public Long createItem(ItemSaveReqVO req) { ItemDO d = BeanUtils.toBean(req, ItemDO.class); itemMapper.insert(d); return d.getId(); }\n"
                "  public void updateItem(ItemSaveReqVO req) { ItemDO d = BeanUtils.toBean(req, ItemDO.class); itemMapper.updateById(d); }\n"
                "}\n",
                encoding="utf-8",
            )
            docs = {
                "paths": {
                    "/admin-api/demo/item/get": {"get": {"responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/ItemResp"}}}}}}},
                    "/admin-api/demo/item/create": {"post": {"tags": ["管理后台 - 示例"], "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/ItemReq"}}}}, "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultLong"}}}}}}},
                    "/admin-api/demo/item/update": {"put": {"tags": ["管理后台 - 示例"], "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/ItemReq"}}}}, "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultBoolean"}}}}}}},
                },
                "components": {"schemas": {
                    "CommonResultLong": {"type": "object", "properties": {"code": {"type": "integer"}, "data": {"type": "integer"}}},
                    "CommonResultBoolean": {"type": "object", "properties": {"code": {"type": "integer"}, "data": {"type": "boolean"}}},
                    "ItemReq": {"type": "object", "required": ["name"], "properties": {"id": {"type": "integer"}, "name": {"type": "string", "description": "名称"}}},
                    "ItemResp": {"type": "object", "properties": {"data": {"type": "object", "properties": {"id": {"type": "integer"}, "name": {"type": "string"}}}}},
                }},
            }
            source = YudaoSource(troot, release="v-warm-test")
            source.warm()

            orig_java_files = source._java_files
            service_calls = []

            def counting_java_files(suffix):
                if suffix == "ServiceImpl.java":
                    service_calls.append(suffix)
                return orig_java_files(suffix)

            peer_acquired = []

            def probe_ui_meta(_src, _ui=None):
                ok = False
                def worker():
                    nonlocal ok
                    if source._instance_lock.acquire(blocking=False):
                        ok = True
                        source._instance_lock.release()
                t = threading.Thread(target=worker)
                t.start()
                t.join(timeout=5)
                peer_acquired.append(ok)
                return cw._compile_ui_metadata(_src, _ui)

            with patch.object(source, "_java_files", side_effect=counting_java_files):
                cws.compile_yudao_write_catalog(
                    docs=docs,
                    source=source,
                    ui=None,
                    dedicated_creates=frozenset(),
                    dedicated_updates=frozenset(),
                    dedicated_statuses=frozenset(),
                    ui_metadata_fn=probe_ui_meta,
                )
            self.assertEqual(len(service_calls), 1)
            self.assertEqual(peer_acquired, [True])

            docs2 = copy.deepcopy(docs)
            warm_yudao_write_catalog(docs=docs2, source=source, ui=None)
            port = YudaoConventionWritePort(FakeYudaoClient(), FakeGoalData(docs2, source=source))
            with patch.object(cw, "compile_yudao_write_catalog", side_effect=AssertionError("expected warm cache hit")):
                updates = port.update_specs()
            self.assertIn("demo/item", updates)

    def test_b3_f1_nested_vo_schema_label_boundary_and_approval_card_labels(self):
        from web_operation_agent.business.compiled_writes import CompiledAggregateUpdateHandler

        def _json_req(props, required=None):
            return {"content": {"application/json": {"schema": {"type": "object", "required": list(required or ()), "properties": props}}}}

        def _bool_resp():
            return {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultBoolean"}}}}}

        with tempfile.TemporaryDirectory() as tmp:
            troot = Path(tmp)
            _write_synthetic_release(troot)
            erp_mod = troot / "server/yudao-module-erp/src/main/java/cn/iocoder/yudao/module/erp"
            (erp_mod / "controller/admin/sale/vo").mkdir(parents=True, exist_ok=True)
            (erp_mod / "dal/dataobject/sale").mkdir(parents=True, exist_ok=True)
            (erp_mod / "service/sale").mkdir(parents=True, exist_ok=True)
            (erp_mod / "dal/dataobject/sale/ErpSaleOrderDO.java").write_text(
                "package cn.iocoder.yudao.module.erp.dal.dataobject.sale;\n"
                "public class ErpSaleOrderDO { private Long id; private String remark; }\n",
                encoding="utf-8",
            )
            (erp_mod / "controller/admin/sale/vo/ErpSaleOrderSaveReqVO.java").write_text(
                "package cn.iocoder.yudao.module.erp.controller.admin.sale.vo;\n"
                "import io.swagger.v3.oas.annotations.media.Schema;\n"
                "import jakarta.validation.constraints.NotNull;\n"
                "import java.math.BigDecimal;\n"
                "import java.util.List;\n"
                "public class ErpSaleOrderSaveReqVO {\n"
                "    private Long id;\n"
                "    @Schema(description = \"备注\")\n"
                "    private String remark;\n"
                "    @Schema(description = \"订单清单列表\")\n"
                "    private List<Item> items;\n"
                "    public static class Item {\n"
                "        @Schema(description = \"订单项编号\")\n"
                "        private Long id;\n"
                "        @Schema(description = \"产品单价\")\n"
                "        private BigDecimal productPrice;\n"
                "        @Schema(description = \"产品数量\")\n"
                "        @NotNull\n"
                "        private BigDecimal count;\n"
                "        private String rawCode;\n"
                "        // @Schema(description = \"旧注释标签\")\n"
                "        private String commentFollowing;\n"
                "    }\n"
                "}\n",
                encoding="utf-8",
            )
            (erp_mod / "controller/admin/sale/vo/ErpSaleOrderRespVO.java").write_text(
                "package cn.iocoder.yudao.module.erp.controller.admin.sale.vo;\n"
                "import io.swagger.v3.oas.annotations.media.Schema;\n"
                "import java.math.BigDecimal;\n"
                "import java.util.List;\n"
                "public class ErpSaleOrderRespVO {\n"
                "    private Long id;\n"
                "    private String remark;\n"
                "    private List<Item> items;\n"
                "    public static class Item {\n"
                "        private Long id;\n"
                "        @Schema(description = \"产品单价\")\n"
                "        private BigDecimal productPrice;\n"
                "        @Schema(description = \"产品数量\")\n"
                "        private BigDecimal count;\n"
                "        private String rawCode;\n"
                "        private String commentFollowing;\n"
                "    }\n"
                "}\n",
                encoding="utf-8",
            )
            (erp_mod / "controller/admin/sale/ErpSaleOrderController.java").write_text(
                "package cn.iocoder.yudao.module.erp.controller.admin.sale;\n"
                "import cn.iocoder.yudao.module.erp.controller.admin.sale.vo.*;\n"
                "@RequestMapping(\"/erp/sale-order\")\n"
                "public class ErpSaleOrderController {\n"
                "    private ErpSaleOrderService saleOrderService;\n"
                "    @GetMapping(\"/get\") public CommonResult<ErpSaleOrderRespVO> get(@RequestParam(\"id\") Long id) { return success(saleOrderService.get(id)); }\n"
                "    @PutMapping(\"/update\") public CommonResult<Boolean> update(@RequestBody ErpSaleOrderSaveReqVO req) { saleOrderService.update(req); return success(true); }\n"
                "}\n",
                encoding="utf-8",
            )
            (erp_mod / "service/sale/ErpSaleOrderServiceImpl.java").write_text(
                "package cn.iocoder.yudao.module.erp.service.sale;\n"
                "public class ErpSaleOrderServiceImpl {\n"
                "    public void update(ErpSaleOrderSaveReqVO req) { mapper.updateById(req); }\n"
                "}\n",
                encoding="utf-8",
            )
            # Simulate OpenAPI shared "Item" collision where Item lacks productPrice & has conflicting count description
            docs = {
                "paths": {
                    "/admin-api/erp/sale-order/page": {"get": {"responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/ListPage"}}}}}}},
                    "/admin-api/erp/sale-order/get": {"get": {"responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/SaleResp"}}}}}}},
                    "/admin-api/erp/sale-order/update": {
                        "put": {
                            "tags": ["管理后台 - ERP 销售订单"],
                            "requestBody": _json_req({
                                "id": {"type": "integer"},
                                "remark": {"type": "string"},
                                "items": {"type": "array", "items": {"$ref": "#/components/schemas/Item"}},
                            }),
                            "responses": _bool_resp(),
                        }
                    },
                },
                "components": {
                    "schemas": {
                        "CommonResultBoolean": {"type": "object", "properties": {"code": {"type": "integer"}, "data": {"type": "boolean"}}},
                        "ListPage": {"type": "object", "properties": {"data": {"type": "object", "properties": {"list": {"type": "array", "items": {"type": "object"}}}}}},
                        "Item": {"type": "object", "properties": {"id": {"type": "integer"}, "count": {"type": "number", "description": "碰撞后的错误数量描述"}}},
                        "SaleResp": {"type": "object", "properties": {"data": {"type": "object", "properties": {"id": {"type": "integer"}, "remark": {"type": "string"}, "items": {"type": "array", "items": {"$ref": "#/components/schemas/Item"}}}}}},
                    }
                },
            }

            class SaleClient(FakeYudaoClient):
                def __init__(self):
                    super().__init__()
                    self.records[("erp/sale-order", 10)] = {
                        "id": 10,
                        "name": "销售订单10",
                        "remark": "原备注",
                        "items": [{"id": 101, "productPrice": 12.5, "count": 2, "rawCode": "R1", "commentFollowing": "C1"}],
                    }

            port = YudaoConventionWritePort(SaleClient(), FakeGoalData(docs, source=YudaoSource(troot, release="v-b3-f1")))
            agg = port.aggregate_update_specs()["erp/sale-order"]
            by_name = {f.name: f for f in agg.collections[0].fields}
            self.assertEqual(by_name["productPrice"].label, "产品单价")
            self.assertEqual(by_name["count"].label, "产品数量")
            self.assertEqual(by_name["rawCode"].label, "rawCode")
            self.assertEqual(by_name["commentFollowing"].label, "commentFollowing")

            handler = CompiledAggregateUpdateHandler(port)
            spec = handler.prepare(
                {
                    "entity": "erp/sale-order",
                    "target": "销售订单10（ID=10）",
                    "line_changes": [{"collection": "items", "match": "#1", "changes": [{"field": "count", "value": 5}]}],
                },
                context=_ctx(),
            )
            detail_labels = [d.label for d in spec.details]
            self.assertTrue(any("产品数量" in lbl for lbl in detail_labels))
            self.assertFalse(any("产品单价" in lbl for lbl in detail_labels))

    def test_b3_fix2_mq_producer_client_template_and_auth_config_hard_exclusions(self):
        from web_operation_agent_yudao.rules import compiled_write_source as cws

        with tempfile.TemporaryDirectory() as tmp:
            troot = Path(tmp)
            _write_synthetic_release(troot)
            sys_mod = troot / "server/yudao-module-system/src/main/java/cn/iocoder/yudao/module/system"
            pms_mod = troot / "server/yudao-module-pms/src/main/java/cn/iocoder/yudao/module/pms"
            crm_mod = troot / "server/yudao-module-crm/src/main/java/cn/iocoder/yudao/module/crm"
            for p in (
                sys_mod / "controller/admin/user/vo", sys_mod / "service/user", sys_mod / "dal/dataobject/user",
                sys_mod / "controller/admin/tenant/vo", sys_mod / "service/tenant", sys_mod / "dal/dataobject/tenant",
                sys_mod / "controller/admin/permission/vo", sys_mod / "service/permission", sys_mod / "dal/dataobject/permission",
                sys_mod / "controller/admin/oauth2/vo", sys_mod / "service/oauth2", sys_mod / "dal/dataobject/oauth2",
                sys_mod / "controller/admin/social/vo", sys_mod / "service/social", sys_mod / "dal/dataobject/social",
                pms_mod / "controller/admin/kb/vo", pms_mod / "service/kb", pms_mod / "dal/dataobject/kb",
                crm_mod / "controller/admin/contract/vo", crm_mod / "service/contract", crm_mod / "dal/dataobject/contract",
            ):
                p.mkdir(parents=True, exist_ok=True)

            # 1) User update calling publishUserProfileUpdatedIfChanged -> adminUserProducer (MQ) must be blocked
            (sys_mod / "dal/dataobject/user/AdminUserDO.java").write_text("package p;\npublic class AdminUserDO { private Long id; private String nickname; }\n", encoding="utf-8")
            (sys_mod / "controller/admin/user/vo/UserSaveReqVO.java").write_text("package p;\npublic class UserSaveReqVO { private Long id; private String nickname; }\n", encoding="utf-8")
            (sys_mod / "controller/admin/user/vo/UserProfileUpdateReqVO.java").write_text("package p;\npublic class UserProfileUpdateReqVO { private String nickname; }\n", encoding="utf-8")
            (sys_mod / "controller/admin/user/UserController.java").write_text(
                "package p;\n@RequestMapping(\"/system/user\")\npublic class UserController {\n"
                "  private AdminUserService userService;\n"
                "  @PutMapping(\"/update\") public CommonResult<Boolean> update(@RequestBody UserSaveReqVO req) { userService.updateUser(req); return success(true); }\n"
                "}\n", encoding="utf-8",
            )
            (sys_mod / "controller/admin/user/UserProfileController.java").write_text(
                "package p;\n@RequestMapping(\"/system/user/profile\")\npublic class UserProfileController {\n"
                "  private AdminUserService userService;\n"
                "  @PutMapping(\"/update\") public CommonResult<Boolean> update(@RequestBody UserProfileUpdateReqVO req) { userService.updateUserProfile(1L, req); return success(true); }\n"
                "}\n", encoding="utf-8",
            )
            (sys_mod / "service/user/AdminUserServiceImpl.java").write_text(
                "package p;\npublic class AdminUserServiceImpl {\n"
                "  private AdminUserMapper userMapper;\n"
                "  private AdminUserProducer adminUserProducer;\n"
                "  public void updateUser(UserSaveReqVO req) { userMapper.updateById(req); publishUserProfileUpdatedIfChanged(req); }\n"
                "  public void updateUserProfile(Long id, UserProfileUpdateReqVO req) { userMapper.updateById(req); publishUserProfileUpdatedIfChanged(req); }\n"
                "  private void publishUserProfileUpdatedIfChanged(Object req) { adminUserProducer.sendUserProfileUpdateMessage(1L, \"a\", null); }\n"
                "}\n", encoding="utf-8",
            )
            # 2) Client & Template field dependency calls must be rejected
            (crm_mod / "dal/dataobject/contract/DemoClientDO.java").write_text("package p;\npublic class DemoClientDO { private Long id; private String name; }\n", encoding="utf-8")
            (crm_mod / "controller/admin/contract/vo/DemoClientVO.java").write_text("package p;\npublic class DemoClientVO { private Long id; private String name; }\n", encoding="utf-8")
            (crm_mod / "controller/admin/contract/DemoClientController.java").write_text(
                "package p;\n@RequestMapping(\"/demo/client-call\")\npublic class DemoClientController {\n"
                "  private DemoClientCallService clientCallService;\n"
                "  @PutMapping(\"/update\") public CommonResult<Boolean> u(@RequestBody DemoClientVO r) { clientCallService.update(r); return success(true); }\n"
                "}\n", encoding="utf-8",
            )
            (crm_mod / "service/contract/DemoClientCallServiceImpl.java").write_text(
                "package p;\npublic class DemoClientCallServiceImpl {\n"
                "  private SmsClient smsClient;\n"
                "  public void update(DemoClientVO r) { mapper.updateById(r); smsClient.sendSms(1L); }\n"
                "}\n", encoding="utf-8",
            )
            (crm_mod / "controller/admin/contract/DemoTemplateController.java").write_text(
                "package p;\n@RequestMapping(\"/demo/template-call\")\npublic class DemoTemplateController {\n"
                "  private DemoTemplateCallService templateCallService;\n"
                "  @PutMapping(\"/update\") public CommonResult<Boolean> u(@RequestBody DemoClientVO r) { templateCallService.update(r); return success(true); }\n"
                "}\n", encoding="utf-8",
            )
            (crm_mod / "service/contract/DemoTemplateCallServiceImpl.java").write_text(
                "package p;\npublic class DemoTemplateCallServiceImpl {\n"
                "  private StringRedisTemplate cache;\n"
                "  public void update(DemoClientVO r) { mapper.updateById(r); cache.delete(\"k\"); }\n"
                "}\n", encoding="utf-8",
            )
            # 3) Permission / Role / Menu / Tenant / TenantPackage / OAuth2Client / SocialClient / ContentPermission
            for mod_dir, ctrl_name, svc_name, path_prefix, vo_name in (
                (sys_mod / "controller/admin/permission", "RoleController", "RoleService", "/system/role", "RoleVO"),
                (sys_mod / "controller/admin/permission", "MenuController", "MenuService", "/system/menu", "MenuVO"),
                (sys_mod / "controller/admin/tenant", "TenantController", "TenantService", "/system/tenant", "TenantVO"),
                (sys_mod / "controller/admin/tenant", "TenantPackageController", "TenantPackageService", "/system/tenant-package", "TenantPkgVO"),
                (sys_mod / "controller/admin/oauth2", "OAuth2ClientController", "OAuth2ClientService", "/system/oauth2-client", "OAuth2ClientVO"),
                (sys_mod / "controller/admin/social", "SocialClientController", "SocialClientService", "/system/social-client", "SocialClientVO"),
                (pms_mod / "controller/admin/kb", "PmsKnowledgeContentPermissionController", "PmsKnowledgeContentPermissionService", "/pms/kb/content-permission", "PermVO"),
            ):
                (mod_dir / "vo" / f"{vo_name}.java").write_text(f"package p;\npublic class {vo_name} {{ private Long id; private String name; }}\n", encoding="utf-8")
                (mod_dir / f"{ctrl_name}.java").write_text(
                    f"package p;\n@RequestMapping(\"{path_prefix}\")\npublic class {ctrl_name} {{\n"
                    f"  private {svc_name} targetService;\n"
                    f"  @PostMapping(\"/create\") public CommonResult<Long> c(@RequestBody {vo_name} r) {{ return success(targetService.create(r)); }}\n"
                    f"  @PutMapping(\"/update\") public CommonResult<Boolean> u(@RequestBody {vo_name} r) {{ targetService.update(r); return success(true); }}\n"
                    "}\n", encoding="utf-8",
                )
            for svc_dir, svc_impl in (
                (sys_mod / "service/permission", "RoleServiceImpl"),
                (sys_mod / "service/permission", "MenuServiceImpl"),
                (sys_mod / "service/tenant", "TenantServiceImpl"),
                (sys_mod / "service/tenant", "TenantPackageServiceImpl"),
                (sys_mod / "service/oauth2", "OAuth2ClientServiceImpl"),
                (sys_mod / "service/social", "SocialClientServiceImpl"),
                (pms_mod / "service/kb", "PmsKnowledgeContentPermissionServiceImpl"),
            ):
                (svc_dir / f"{svc_impl}.java").write_text(
                    f"package p;\npublic class {svc_impl} {{\n"
                    "  public Long create(Object r) { mapper.insert(r); return 1L; }\n"
                    "  public void update(Object r) { mapper.updateById(r); }\n"
                    "}\n", encoding="utf-8",
                )
            # 4) CrmPermissionService.createPermission remains allowed (B3 companion allowlist preserved)
            (crm_mod / "controller/admin/contract/CrmContractController.java").write_text(
                "package p;\n@RequestMapping(\"/crm/contract-demo\")\npublic class CrmContractController {\n"
                "  private CrmContractDemoService contractDemoService;\n"
                "  @PostMapping(\"/create\") public CommonResult<Long> c(@RequestBody DemoClientVO r) { return success(contractDemoService.create(r)); }\n"
                "}\n", encoding="utf-8",
            )
            (crm_mod / "service/contract/CrmContractDemoServiceImpl.java").write_text(
                "package p;\npublic class CrmContractDemoServiceImpl {\n"
                "  private CrmPermissionService crmPermissionService;\n"
                "  public Long create(DemoClientVO r) { mapper.insert(r); crmPermissionService.createPermission(1L); return 1L; }\n"
                "}\n", encoding="utf-8",
            )

            schemas = {
                "CommonResultLong": {"type": "object", "properties": {"code": {"type": "integer"}, "data": {"type": "integer"}}},
                "CommonResultBoolean": {"type": "object", "properties": {"code": {"type": "integer"}, "data": {"type": "boolean"}}},
                "SimpleReq": {"type": "object", "properties": {"id": {"type": "integer"}, "name": {"type": "string"}, "nickname": {"type": "string"}}},
                "SimpleResp": {"type": "object", "properties": {"data": {"type": "object", "properties": {"id": {"type": "integer"}, "name": {"type": "string"}, "nickname": {"type": "string"}}}}},
            }
            paths = {}
            for ent in (
                "system/user", "system/user/profile", "demo/client-call", "demo/template-call",
                "system/role", "system/menu", "system/tenant", "system/tenant-package",
                "system/oauth2-client", "system/social-client", "pms/kb/content-permission", "crm/contract-demo",
            ):
                paths[f"/admin-api/{ent}/get"] = {"get": {"responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/SimpleResp"}}}}}}}
                if ent not in {"system/user", "system/user/profile", "demo/client-call", "demo/template-call"}:
                    paths[f"/admin-api/{ent}/create"] = {"post": {"requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/SimpleReq"}}}}, "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultLong"}}}}}}}
                paths[f"/admin-api/{ent}/update"] = {"put": {"requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/SimpleReq"}}}}, "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultBoolean"}}}}}}}
            docs = {"paths": paths, "components": {"schemas": schemas}}
            src = YudaoSource(troot, release="v-b3-fix2")
            cat = cws.compile_yudao_write_catalog(
                docs=docs, source=src, ui=None, dedicated_creates=frozenset(),
                dedicated_updates=frozenset(), dedicated_statuses=frozenset(),
                ui_metadata_fn=lambda _s, _u=None: ({}, {}, {}),
            )
            for blocked_ent in (
                "system/user", "system/user/profile", "demo/client-call", "demo/template-call",
                "system/role", "system/menu", "system/tenant", "system/tenant-package",
                "system/oauth2-client", "system/social-client", "pms/kb/content-permission",
            ):
                self.assertNotIn(blocked_ent, cat["updates"], f"{blocked_ent} leaked into updates")
                self.assertNotIn(blocked_ent, cat["creates"], f"{blocked_ent} leaked into creates")
            self.assertIn("crm/contract-demo", cat["creates"])

            # Direct _analyze_service_method check confirms service-type blocking even outside _blocked(entity)
            self.assertFalse(cws._analyze_service_method(src, cws.ControllerEndpointAST("p", "Put", "TenantPackageService", "update", "", "", ()))[0])
            self.assertFalse(cws._analyze_service_method(src, cws.ControllerEndpointAST("p", "Put", "PmsKnowledgeContentPermissionService", "update", "", "", ()))[0])
            self.assertFalse(cws._analyze_service_method(src, cws.ControllerEndpointAST("p", "Put", "OAuth2ClientService", "update", "", "", ()))[0])
            self.assertFalse(cws._analyze_service_method(src, cws.ControllerEndpointAST("p", "Put", "SocialClientService", "update", "", "", ()))[0])

    def test_b3_fix3_cond_side_effect_fields_kept_in_spec_and_immutable_fields(self):
        from web_operation_agent.business.convention_writes import ConventionUpdateHandler

        def _json_req(props, required=None):
            return {"content": {"application/json": {"schema": {"type": "object", "required": list(required or ()), "properties": props}}}}

        def _bool_resp():
            return {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultBoolean"}}}}}

        with tempfile.TemporaryDirectory() as tmp:
            troot = Path(tmp)
            _write_synthetic_release(troot)
            mem_mod = troot / "server/yudao-module-member/src/main/java/cn/iocoder/yudao/module/member"
            for p in (mem_mod / "controller/admin/user/vo", mem_mod / "dal/dataobject/user", mem_mod / "service/user"):
                p.mkdir(parents=True, exist_ok=True)
            (mem_mod / "dal/dataobject/user/MemberUserDO.java").write_text(
                "package p;\npublic class MemberUserDO { private Long id; private Integer status; private String mark; }\n",
                encoding="utf-8",
            )
            (mem_mod / "controller/admin/user/vo/MemberUserUpdateReqVO.java").write_text(
                "package p;\nimport jakarta.validation.constraints.NotNull;\n"
                "public class MemberUserUpdateReqVO {\n"
                "  @NotNull private Long id;\n"
                "  @NotNull private Integer status;\n"
                "  private String mark;\n"
                "}\n",
                encoding="utf-8",
            )
            (mem_mod / "controller/admin/user/vo/MemberUserRespVO.java").write_text(
                "package p;\npublic class MemberUserRespVO { private Long id; private Integer status; private String mark; }\n",
                encoding="utf-8",
            )
            (mem_mod / "controller/admin/user/MemberUserController.java").write_text(
                "package p;\n@RequestMapping(\"/member/user\")\npublic class MemberUserController {\n"
                "  private MemberUserService userService;\n"
                "  @GetMapping(\"/get\") public CommonResult<MemberUserRespVO> get(@RequestParam(\"id\") Long id) { return success(userService.getUser(id)); }\n"
                "  @PutMapping(\"/update\") public CommonResult<Boolean> update(@RequestBody MemberUserUpdateReqVO req) { userService.updateUser(req); return success(true); }\n"
                "}\n",
                encoding="utf-8",
            )
            (mem_mod / "service/user/MemberUserServiceImpl.java").write_text(
                "package p;\npublic class MemberUserServiceImpl {\n"
                "  private MemberUserMapper memberUserMapper;\n"
                "  private OAuth2TokenCommonApi oauth2TokenApi;\n"
                "  public void updateUser(MemberUserUpdateReqVO req) {\n"
                "    MemberUserDO updateObj = BeanUtils.toBean(req, MemberUserDO.class);\n"
                "    memberUserMapper.updateById(updateObj);\n"
                "    if (CommonStatusEnum.isDisable(updateObj.getStatus())) {\n"
                "      oauth2TokenApi.removeAccessToken(updateObj.getId(), 1);\n"
                "    }\n"
                "  }\n"
                "}\n",
                encoding="utf-8",
            )
            docs = {
                "paths": {
                    "/admin-api/member/user/page": {"get": {"responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/ListPage"}}}}}}},
                    "/admin-api/member/user/get": {"get": {"responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/MemResp"}}}}}}},
                    "/admin-api/member/user/update": {
                        "put": {
                            "tags": ["管理后台 - 会员用户"],
                            "requestBody": _json_req({
                                "id": {"type": "integer"},
                                "status": {"type": "integer", "description": "状态"},
                                "mark": {"type": "string", "description": "备注"},
                            }, required=["id", "status"]),
                            "responses": _bool_resp(),
                        }
                    },
                },
                "components": {
                    "schemas": {
                        "CommonResultBoolean": {"type": "object", "properties": {"code": {"type": "integer"}, "data": {"type": "boolean"}}},
                        "ListPage": {"type": "object", "properties": {"data": {"type": "object", "properties": {"list": {"type": "array", "items": {"type": "object"}}}}}},
                        "MemResp": {"type": "object", "properties": {"data": {"type": "object", "properties": {"id": {"type": "integer"}, "status": {"type": "integer"}, "mark": {"type": "string"}}}}},
                    }
                },
            }

            class MemberClient(FakeYudaoClient):
                def __init__(self):
                    super().__init__()
                    self.records[("member/user", 42)] = {"id": 42, "name": "会员甲", "status": 0, "mark": "旧备注"}

            port = YudaoConventionWritePort(MemberClient(), FakeGoalData(docs, source=YudaoSource(troot, release="v-b3-fix3")))
            spec = port.update_specs()["member/user"]
            self.assertIn("status", [f.name for f in spec.fields])
            self.assertIn("status", port._immutable_fields.get("member/user", ()))

            handler = ConventionUpdateHandler(port)
            prop = handler.prepare(
                {"entity": "member/user", "target": "会员甲（ID=42）", "changes": [{"field": "mark", "value": "新备注"}]},
                context=_ctx(),
            )
            self.assertEqual(prop.args["payload"]["status"], 0)
            self.assertEqual(prop.args["payload"]["mark"], "新备注")
            with self.assertRaises(BusinessToolRequestError):
                handler.prepare(
                    {"entity": "member/user", "target": "会员甲（ID=42）", "changes": [{"field": "status", "value": 1}]},
                    context=_ctx(),
                )

    def test_b3_fix4_dangerous_service_word_boundaries(self):
        from web_operation_agent_yudao.rules import compiled_write_source as cws

        for blocked in (
            "BpmTaskService",
            "TaskService",
            "PayOrderService",
            "PayAppService",
            "BpmProcessInstanceApi",
            "BpmProcessInstanceService",
            "PayWalletService",
            "SmsSendService",
            "MailSendService",
            "NotifySendService",
            "AdminUserProducer",
        ):
            self.assertIsNotNone(cws._DANGEROUS_SERVICE_TYPES.search(blocked), f"Expected {blocked} blocked")

        for allowed in (
            "OaTaskService",
            "MesProTaskService",
            "MesWmStockTakingTaskService",
            "ErpFinancePaymentService",
        ):
            self.assertIsNone(cws._DANGEROUS_SERVICE_TYPES.search(allowed), f"Expected {allowed} allowed")

    def test_b3_fix4_exclusions_for_unmentioned_name_rewrite_and_required_task_page(self):
        with tempfile.TemporaryDirectory() as tmp:
            troot = Path(tmp)
            _write_synthetic_release(troot)
            work_mod = troot / "server/yudao-module-work/src/main/java/cn/iocoder/yudao/module/work"
            (work_mod / "controller/admin/task/vo").mkdir(parents=True, exist_ok=True)
            (work_mod / "service/task").mkdir(parents=True, exist_ok=True)
            (work_mod / "dal/dataobject/task").mkdir(parents=True, exist_ok=True)
            (work_mod / "dal/dataobject/task/WorkTaskDO.java").write_text(
                "package p;\npublic class WorkTaskDO { private Long id; private String name; private String remark; }\n",
                encoding="utf-8",
            )
            (work_mod / "controller/admin/task/vo/WorkTaskSaveReqVO.java").write_text(
                "package p;\npublic class WorkTaskSaveReqVO { private Long id; private String remark; }\n",
                encoding="utf-8",
            )
            (work_mod / "controller/admin/task/WorkTaskController.java").write_text(
                "package p;\n@RequestMapping(\"/work/task\")\npublic class WorkTaskController {\n"
                "  private WorkTaskService taskService;\n"
                "  @PutMapping(\"/update\") public CommonResult<Boolean> update(@RequestBody WorkTaskSaveReqVO reqVO) { taskService.updateTask(reqVO); return success(true); }\n"
                "}\n",
                encoding="utf-8",
            )
            (work_mod / "service/task/WorkTaskServiceImpl.java").write_text(
                "package p;\npublic class WorkTaskServiceImpl implements WorkTaskService {\n"
                "  private WorkTaskMapper mapper;\n"
                "  public void updateTask(WorkTaskSaveReqVO updateReqVO) {\n"
                "    WorkTaskDO updateObj = BeanUtils.toBean(updateReqVO, WorkTaskDO.class).setName(buildName());\n"
                "    mapper.updateById(updateObj);\n"
                "  }\n"
                "}\n",
                encoding="utf-8",
            )
            docs = {
                "paths": {
                    "/admin-api/work/task/get": {"get": {"responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/WorkResp"}}}}}}},
                    "/admin-api/work/task/update": {
                        "put": {
                            "tags": ["管理后台 - 工单任务"],
                            "requestBody": {"content": {"application/json": {"schema": {"type": "object", "required": ["id"], "properties": {"id": {"type": "integer"}, "remark": {"type": "string"}}}}}},
                            "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultBoolean"}}}}},
                        }
                    },
                    "/admin-api/work/task-line/page": {
                        "get": {
                            "parameters": [{"name": "taskId", "in": "query", "required": True, "schema": {"type": "integer"}}],
                            "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultBoolean"}}}}},
                        }
                    },
                    "/admin-api/work/task-line/get": {"get": {"responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/LineResp"}}}}}}},
                    "/admin-api/work/task-line/create": {
                        "post": {
                            "tags": ["管理后台 - 任务行"],
                            "requestBody": {"content": {"application/json": {"schema": {"type": "object", "required": ["taskId"], "properties": {"taskId": {"type": "integer"}, "remark": {"type": "string"}}}}}},
                            "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultLong"}}}}},
                        }
                    },
                    "/admin-api/work/task-line/update": {
                        "put": {
                            "tags": ["管理后台 - 任务行"],
                            "requestBody": {"content": {"application/json": {"schema": {"type": "object", "required": ["id"], "properties": {"id": {"type": "integer"}, "remark": {"type": "string"}}}}}},
                            "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultBoolean"}}}}},
                        }
                    },
                },
                "components": {
                    "schemas": {
                        "CommonResultBoolean": {"type": "object", "properties": {"code": {"type": "integer"}, "data": {"type": "boolean"}}},
                        "CommonResultLong": {"type": "object", "properties": {"code": {"type": "integer"}, "data": {"type": "integer"}}},
                        "WorkResp": {"type": "object", "properties": {"data": {"type": "object", "properties": {"id": {"type": "integer"}, "name": {"type": "string"}, "remark": {"type": "string"}}}}},
                        "LineResp": {"type": "object", "properties": {"data": {"type": "object", "properties": {"id": {"type": "integer"}, "taskId": {"type": "integer"}, "remark": {"type": "string"}}}}},
                    }
                },
            }
            port = YudaoConventionWritePort(FakeYudaoClient(), FakeGoalData(docs, source=YudaoSource(troot, release="v-b3-fix4-excl")))
            updates = port.update_specs()
            creates = port.create_specs()
            self.assertNotIn("work/task", updates)
            self.assertNotIn("work/task-line", updates)
            self.assertIn("work/task-line", creates)

    def test_w0_2hop_positive_proof_security_boundaries_and_ai_chat_role(self):
        with tempfile.TemporaryDirectory() as tmp:
            troot = Path(tmp)
            _write_synthetic_release(troot)
            mod = troot / "server/yudao-module-work/src/main/java/cn/iocoder/yudao/module/work"
            for sub in ("controller/admin/item/vo", "service/item", "service/helper", "dal/dataobject/item", "dal/mysql/item"):
                (mod / sub).mkdir(parents=True, exist_ok=True)
            (mod / "dal/dataobject/item/WorkItemDO.java").write_text(
                "@TableName(\"work_item\")\npublic class WorkItemDO { private Long id; private String name; }\n",
                encoding="utf-8",
            )
            (mod / "dal/dataobject/item/WorkLogDO.java").write_text(
                "@TableName(\"work_log\")\npublic class WorkLogDO { private Long id; private Long itemId; }\n",
                encoding="utf-8",
            )
            (mod / "controller/admin/item/vo/WorkItemSaveReqVO.java").write_text(
                "public class WorkItemSaveReqVO { private Long id; private String name; }\n",
                encoding="utf-8",
            )
            (mod / "controller/admin/item/vo/WorkItemRespVO.java").write_text(
                "public class WorkItemRespVO { private Long id; private String name; }\n",
                encoding="utf-8",
            )
            # Safe 2-hop helper service
            (mod / "service/helper/WorkHelperServiceImpl.java").write_text(
                "public class WorkHelperServiceImpl implements WorkHelperService {\n"
                "  private WorkLogMapper logMapper;\n"
                "  public void writeLog(Long itemId) { logMapper.insert(new WorkLogDO()); }\n"
                "}\n",
                encoding="utf-8",
            )
            # Async callee -> must be rejected
            (mod / "service/helper/AsyncHelperServiceImpl.java").write_text(
                "public class AsyncHelperServiceImpl implements AsyncHelperService {\n"
                "  private WorkLogMapper logMapper;\n"
                "  @Async\n"
                "  public void writeAsync(Long itemId) { logMapper.insert(new WorkLogDO()); }\n"
                "}\n",
                encoding="utf-8",
            )
            # Allowed owner CRM permission service + blocked RBAC/Menu/Async/MQ/Pay/Client
            (mod / "service/helper/CrmPermissionServiceImpl.java").write_text(
                "public class CrmPermissionServiceImpl implements CrmPermissionService {\n"
                "  private CrmPermissionMapper crmPermissionMapper;\n"
                "  public void createPermission(Long bizId) { crmPermissionMapper.insert(new CrmPermissionDO()); }\n"
                "}\n",
                encoding="utf-8",
            )
            (mod / "service/helper/AiChatRoleServiceImpl.java").write_text(
                "public class AiChatRoleServiceImpl implements AiChatRoleService {\n"
                "  private AiChatRoleMapper chatRoleMapper;\n"
                "  public Long createChatRole(WorkItemSaveReqVO reqVO) { chatRoleMapper.insert(null); return 1L; }\n"
                "}\n",
                encoding="utf-8",
            )
            (mod / "service/helper/RbacTouchServiceImpl.java").write_text(
                "public class RbacTouchServiceImpl implements RbacTouchService {\n"
                "  private RoleMapper roleMapper;\n"
                "  public void touch() { roleMapper.insert(null); }\n"
                "}\n",
                encoding="utf-8",
            )
            (mod / "service/item/WorkItemServiceImpl.java").write_text(
                "public class WorkItemServiceImpl implements WorkItemService {\n"
                "  private WorkItemMapper itemMapper;\n"
                "  private WorkHelperService helperService;\n"
                "  private CrmPermissionService permissionService;\n"
                "  private AsyncHelperService asyncHelperService;\n"
                "  private RbacTouchService rbacTouchService;\n"
                "  private PayClient payClient;\n"
                "  public Long createSafe(WorkItemSaveReqVO reqVO) { itemMapper.insert(null); helperService.writeLog(1L); permissionService.createPermission(1L); return 1L; }\n"
                "  public Long createAsync(WorkItemSaveReqVO reqVO) { itemMapper.insert(null); asyncHelperService.writeAsync(1L); return 1L; }\n"
                "  public Long createRbac(WorkItemSaveReqVO reqVO) { itemMapper.insert(null); rbacTouchService.touch(); return 1L; }\n"
                "  public Long createClient(WorkItemSaveReqVO reqVO) { itemMapper.insert(null); payClient.send(1L); return 1L; }\n"
                "}\n",
                encoding="utf-8",
            )
            for idx, (slug, cname, meth) in enumerate((
                ("work/safe", "WorkSafeController", "createSafe"),
                ("work/async", "WorkAsyncController", "createAsync"),
                ("work/rbac", "WorkRbacController", "createRbac"),
                ("work/client", "WorkClientController", "createClient"),
            )):
                (mod / f"controller/admin/item/{cname}.java").write_text(
                    f"package p;\n@RequestMapping(\"/{slug}\") @RestController public class {cname} {{\n"
                    f"  private WorkItemService workItemService;\n"
                    f"  @PostMapping(\"/create\") public CommonResult<Long> create(@RequestBody WorkItemSaveReqVO reqVO) {{ return success(workItemService.{meth}(reqVO)); }}\n"
                    f"}}\n",
                    encoding="utf-8",
                )
            (mod / "controller/admin/item/WorkChatRoleController.java").write_text(
                "package p;\n@RequestMapping(\"/work/chatrole\") @RestController public class WorkChatRoleController {\n"
                "  private AiChatRoleService aiChatRoleService;\n"
                "  @PostMapping(\"/create\") public CommonResult<Long> create(@RequestBody WorkItemSaveReqVO reqVO) { return success(aiChatRoleService.createChatRole(reqVO)); }\n"
                "}\n",
                encoding="utf-8",
            )
            paths = {}
            for slug in ("work/safe", "work/async", "work/rbac", "work/client", "work/chatrole"):
                paths[f"/admin-api/{slug}/get"] = {"get": {"responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/ItemResp"}}}}}}}
                paths[f"/admin-api/{slug}/create"] = {
                    "post": {
                        "tags": [f"管理后台 - {slug}"],
                        "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/WorkItemSaveReqVO"}}}},
                        "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultLong"}}}}},
                    }
                }
            docs = {
                "paths": paths,
                "components": {
                    "schemas": {
                        "CommonResultLong": {"type": "object", "properties": {"code": {"type": "integer"}, "data": {"type": "integer"}}},
                        "ItemResp": {"type": "object", "properties": {"data": {"type": "object", "properties": {"id": {"type": "integer"}, "name": {"type": "string"}}}}},
                        "WorkItemSaveReqVO": {"type": "object", "required": ["name"], "properties": {"id": {"type": "integer"}, "name": {"type": "string"}}},
                    }
                },
            }
            port = YudaoConventionWritePort(FakeYudaoClient(), FakeGoalData(docs, source=YudaoSource(troot, release="v-w0-2hop")))
            creates = port.create_specs()
            self.assertIn("work/safe", creates)
            self.assertIn("work/chatrole", creates)
            self.assertNotIn("work/async", creates)
            self.assertNotIn("work/rbac", creates)
            self.assertNotIn("work/client", creates)
            se_targets = {s.target for s in creates["work/safe"].side_effects}
            self.assertIn("work_log", se_targets)
            self.assertTrue(any("permission" in t for t in se_targets))

    def test_clean_flat_static_cleanups_subrows_and_vue_required_mismatches(self):
        from web_operation_agent.business.compiled_writes import CompiledCreateSpec
        from web_operation_agent.business.convention_writes import ConventionFieldSpec, ConventionUpdateSpec
        import web_operation_agent_yudao.writes.convention_catalog as _cc

        # Reload unpatched _prune_clean_flat_catalog (setUp bypasses pruning for raw compiler tests).
        self.doCleanups()
        _prune_clean_flat_catalog = _cc._prune_clean_flat_catalog

        f_req_id = ConventionFieldSpec(name="dictType", kind="string", label="字典类型", required=True)
        f_lbl = ConventionFieldSpec(name="label", kind="string", label="标签", required=True)
        f_opt_openapi = ConventionFieldSpec(name="remark", kind="string", label="备注", required=True)
        creates = {
            "mes/dv/repair": CompiledCreateSpec(entity="mes/dv/repair", label="维修", fields=(f_lbl,), defaults=()),
            "mes/dv/repair-line": CompiledCreateSpec(entity="mes/dv/repair-line", label="维修行", fields=(f_lbl,), defaults=()),
            "mes/wm/item-receipt-detail": CompiledCreateSpec(entity="mes/wm/item-receipt-detail", label="明细", fields=(f_lbl,), defaults=()),
            "mes/dv/repair/substep": CompiledCreateSpec(entity="mes/dv/repair/substep", label="子步", fields=(f_lbl,), defaults=()),
            "system/dict-data": CompiledCreateSpec(entity="system/dict-data", label="字典数据", fields=(f_req_id, f_lbl), defaults=()),
            "oa/meeting-room-booking": CompiledCreateSpec(entity="oa/meeting-room-booking", label="会议室预定", fields=(f_lbl, f_opt_openapi), defaults=()),
        }
        updates = {
            "mes/dv/repair-line": ConventionUpdateSpec(entity="mes/dv/repair-line", label="维修行", fields=(f_lbl,)),
            "system/dict-data": ConventionUpdateSpec(entity="system/dict-data", label="字典数据", fields=(f_req_id, f_lbl)),
            "oa/meeting-room-booking": ConventionUpdateSpec(entity="oa/meeting-room-booking", label="会议室预定", fields=(f_lbl,)),
        }
        raw_cat = {
            "creates": creates,
            "excluded_create_reasons": {},
            "updates": updates,
            "aggregates": {},
            "statuses": {},
            "relations": {},
            "immutable_fields": {},
            "nonnull_refusals": {},
            "vue_form_required": {
                "system/dict-data": frozenset({"label"}),
                "oa/meeting-room-booking": frozenset({"label"}),
            },
            "java_create_required": {
                "system/dict-data": frozenset({"dictType", "label"}),
                "oa/meeting-room-booking": frozenset({"label"}),
            },
            "standalone_view_entities": frozenset({"mes/dv/repair", "oa/meeting-room-booking", "system/dict-data"}),
        }
        pruned = _prune_clean_flat_catalog(raw_cat)
        self.assertNotIn("mes/dv/repair-line", pruned["creates"])
        self.assertNotIn("mes/dv/repair-line", pruned["updates"])
        self.assertNotIn("mes/wm/item-receipt-detail", pruned["creates"])
        self.assertNotIn("mes/dv/repair/substep", pruned["creates"])
        self.assertNotIn("system/dict-data", pruned["creates"])
        self.assertNotIn("system/dict-data", pruned["updates"])
        self.assertIn("oa/meeting-room-booking", pruned["creates"])
        remark_field = next(f for f in pruned["creates"]["oa/meeting-room-booking"].fields if f.name == "remark")
        self.assertFalse(remark_field.required)

        # When java_create_required lacks an entity (e.g. Java VO unavailable), do not downgrade OpenAPI required.
        raw_cat_no_java = {**raw_cat, "java_create_required": {}}
        pruned_no_java = _prune_clean_flat_catalog(raw_cat_no_java)
        self.assertIn("system/dict-data", pruned_no_java["creates"])
        self.assertTrue(
            next(f for f in pruned_no_java["creates"]["oa/meeting-room-booking"].fields if f.name == "remark").required
        )

    def test_t12b_dict_vmodel_binding_and_access_time_volatile(self):
        from web_operation_agent.business.convention_writes import ConventionUpdateHandler
        from web_operation_agent.business.errors import BusinessMutationRefusedError
        from web_operation_agent_yudao.writes import convention_writes as cw

        with tempfile.TemporaryDirectory() as tmp:
            troot = Path(tmp)
            _write_synthetic_release(troot)
            utils_dir = troot / "ui/src/utils"
            views_dir = troot / "ui/src/views/hrm/recruit"
            api_dir = troot / "ui/src/api/hrm/recruit"
            utils_dir.mkdir(parents=True, exist_ok=True)
            views_dir.mkdir(parents=True, exist_ok=True)
            api_dir.mkdir(parents=True, exist_ok=True)
            (utils_dir / "dict.ts").write_text(
                "export enum DICT_TYPE {\n  HRM_RECRUIT_SALARY_UNIT = 'hrm_recruit_salary_unit'\n}\n",
                encoding="utf-8",
            )
            (api_dir / "index.ts").write_text(
                "export const updateRecruitPost = (data) => request.put({ url: '/hrm/recruit/post/update', data })\n",
                encoding="utf-8",
            )
            (views_dir / "PostForm.vue").write_text(
                "<script setup lang=\"ts\">\nimport { updateRecruitPost } from '@/api/hrm/recruit'\nconst save = () => updateRecruitPost(formData.value)\n</script>\n"
                "<template><el-form>\n"
                "  <el-form-item label=\"最低薪资\" prop=\"minSalary\">\n"
                "    <el-input-number v-model=\"formData.minSalary\" />\n"
                "    <el-select v-model=\"formData.salaryUnit\">\n"
                "      <el-option v-for=\"dict in getIntDictOptions(DICT_TYPE.HRM_RECRUIT_SALARY_UNIT)\" :key=\"dict.value\" :value=\"dict.value\" />\n"
                "    </el-select>\n"
                "  </el-form-item>\n"
                "</el-form></template>\n",
                encoding="utf-8",
            )
            _labels, dicts, _scales = cw._compile_ui_metadata(YudaoSource(troot, release="v-t12b"), ui=None)
            ent_dicts = dicts.get("hrm/recruit/post") or {}
            self.assertEqual(ent_dicts.get("salaryUnit"), "hrm_recruit_salary_unit")
            self.assertNotIn("minSalary", ent_dicts)

        class AccessClient(FakeYudaoClient):
            def __init__(self):
                super().__init__()
                self.access_seq = 0
                self.stored = {"id": 43, "name": "研发项目", "accessTime": 1000, "updateTime": 1000}
                self.records[("pms/pm/project", 43)] = self.stored

            def get(self, path: str, **params):
                if path == "pms/pm/project/page":
                    return {"list": [{"id": 43, "name": self.stored["name"]}]}
                if path == "pms/pm/project/get":
                    self.access_seq += 1
                    return {**self.stored, "accessTime": 1000 + self.access_seq, "updateTime": 1000 + self.access_seq}
                return super().get(path, **params)

        with tempfile.TemporaryDirectory() as tmp:
            troot = Path(tmp)
            _write_synthetic_release(troot)
            (troot / "ui/src/views/pms/pm/project").mkdir(parents=True, exist_ok=True)
            (troot / "ui/src/api/pms/pm/project").mkdir(parents=True, exist_ok=True)
            (troot / "ui/src/api/pms/pm/project/index.ts").write_text(
                "export const updateProject = (data) => request.put({ url: '/pms/pm/project/update', data })\n",
                encoding="utf-8",
            )
            (troot / "ui/src/views/pms/pm/project/index.vue").write_text(
                "<script setup lang=\"ts\">\nimport { updateProject } from '@/api/pms/pm/project'\nconst save = () => updateProject(formData.value)\n</script>\n"
                "<template><el-form><el-form-item label=\"项目名称\" prop=\"name\"><el-input v-model=\"formData.name\" /></el-form-item></el-form></template>\n",
                encoding="utf-8",
            )
            docs = {
                "paths": {
                    "/admin-api/pms/pm/project/page": {"get": {"parameters": [], "responses": {"200": {"content": {"*/*": {"schema": {"type": "object"}}}}}}},
                    "/admin-api/pms/pm/project/get": {"get": {"parameters": [{"name": "id", "in": "query", "required": True, "schema": {"type": "integer"}}], "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/ProjectResp"}}}}}}},
                    "/admin-api/pms/pm/project/update": {
                        "put": {
                            "tags": ["管理后台 - 项目"],
                            "requestBody": {"content": {"application/json": {"schema": {"type": "object", "required": ["id"], "properties": {"id": {"type": "integer"}, "name": {"type": "string"}}}}}},
                            "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultBoolean"}}}}},
                        }
                    },
                },
                "components": {
                    "schemas": {
                        "CommonResultBoolean": {"type": "object", "properties": {"code": {"type": "integer"}, "data": {"type": "boolean"}}},
                        "ProjectResp": {"type": "object", "properties": {"data": {"type": "object", "properties": {"id": {"type": "integer"}, "name": {"type": "string"}}}}},
                    }
                },
            }
            client = AccessClient()
            port = YudaoConventionWritePort(client, FakeGoalData(docs, source=YudaoSource(troot, release="v-t12b-acc")))
            spec = port.update_specs()["pms/pm/project"]
            self.assertIn("accessTime", spec.volatile_fields)
            ctx = _ctx()
            handler = ConventionUpdateHandler(port)
            prepared = handler.prepare({"entity": "pms/pm/project", "target": "研发项目（ID=43）", "changes": [{"field": "name", "value": "研发项目-二期"}]}, context=ctx)
            res = handler.dispatch(prepared.args, context=ctx)
            self.assertEqual(client.stored["name"], "研发项目-二期")
            self.assertTrue(res.content)

            prepared_drift = handler.prepare({"entity": "pms/pm/project", "target": "研发项目-二期（ID=43）", "changes": [{"field": "name", "value": "研发项目-三期"}]}, context=ctx)
            client.stored["name"] = "并发修改项目"
            with self.assertRaises(BusinessMutationRefusedError):
                handler.dispatch(prepared_drift.args, context=ctx)


if __name__ == "__main__":
    unittest.main()
