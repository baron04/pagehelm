"""Yudao convention write execution, companion readback, and recheck binding tests."""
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


class ConventionReadbackTests(ConventionWriteTestCase):
    def test_erp_line_totals_and_disabled_control_idempotency(self):
        raw = {
            "id": 99,
            "accountId": 998036,
            "items": [
                {"id": 1, "productPrice": 137.013, "count": 10, "taxPercent": 0, "taxPrice": 0},
                {"id": 2, "productPrice": 138.143, "count": 10, "taxPercent": 0, "taxPrice": 0},
            ],
        }
        enriched = _enrich_erp_line_totals("/admin-api/erp/purchase-in/", raw)
        self.assertEqual(enriched["items"][0]["totalProductPrice"], 1370.13)
        self.assertEqual(enriched["items"][0]["totalPrice"], 1370.13)
        self.assertEqual(enriched["items"][1]["totalPrice"], 1381.43)

        disabled_radio = ElementRef(
            ref="e5",
            role="radiogroup",
            name="记录类型",
            tag="div",
            epoch=1,
            attrs={"disabled": "true", "value": "调薪", "field_label": "记录类型"},
        )
        self.assertTrue(_unavailable_already_matches(disabled_radio, "调薪"))
        self.assertFalse(_unavailable_already_matches(disabled_radio, "定薪"))

    def test_step13_compiled_create_defaults_sentinels_jobnumber_and_password_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_synthetic_release(root)
            java_base = root / "server" / "yudao-module-synth" / "src" / "main" / "java" / "pkg"
            (java_base / "vo").mkdir(parents=True)
            (java_base / "ctrl").mkdir(parents=True)
            (java_base / "svc").mkdir(parents=True)
            (java_base / "enums").mkdir(parents=True)
            (java_base / "enums" / "HrmEmployeeIdTypeEnum.java").write_text(
                'package pkg.enums;\npublic enum HrmEmployeeIdTypeEnum {\n  ID_CARD(1, "身份证");\n  private final Integer type; private final String name;\n'
                '  HrmEmployeeIdTypeEnum(Integer type, String name) { this.type = type; this.name = name; }\n'
                '  public Integer getType() { return type; } public String getName() { return name; }\n}\n',
                encoding="utf-8",
            )
            (java_base / "vo" / "CrmReceivableSaveReqVO.java").write_text(
                "package pkg.vo;\npublic class CrmReceivableSaveReqVO {\n"
                "  @NotNull private Long contractId;\n"
                "  @NotNull private Long ownerUserId;\n"
                "  @NotNull private java.math.BigDecimal price;\n"
                "  @NotNull private java.time.LocalDateTime returnTime;\n}\n",
                encoding="utf-8",
            )
            (java_base / "ctrl" / "CrmReceivableController.java").write_text(
                'package pkg.ctrl;\nimport pkg.vo.*;\n@RequestMapping("/crm/receivable")\npublic class CrmReceivableController {\n'
                '  private CrmReceivableService receivableService;\n'
                '  @PostMapping("/create") public CommonResult<Long> create(@RequestBody CrmReceivableSaveReqVO req) { return success(receivableService.createReceivable(req)); }\n}\n',
                encoding="utf-8",
            )
            (java_base / "svc" / "CrmReceivableServiceImpl.java").write_text(
                "package pkg.svc;\npublic class CrmReceivableServiceImpl implements CrmReceivableService {\n"
                "  private CrmReceivablePlanService receivablePlanService;\n"
                "  public Long createReceivable(CrmReceivableSaveReqVO req) { receivablePlanService.updateReceivablePlanReceivableId(1L, 2L); return 2L; }\n}\n",
                encoding="utf-8",
            )
            (java_base / "vo" / "HrmEmployeeSaveReqVO.java").write_text(
                "package pkg.vo;\npublic class HrmEmployeeSaveReqVO {\n"
                "  @NotBlank private String name;\n"
                "  private String jobNumber;\n"
                "  private String country;\n"
                "  @InEnum(HrmEmployeeIdTypeEnum.class) private Integer idType;\n"
                "  @NotNull private Integer entryStatus;\n"
                "  @NotNull private Integer type;\n"
                "  @NotNull private Integer probation;\n"
                "  @NotNull private Long deptId;\n}\n",
                encoding="utf-8",
            )
            (java_base / "ctrl" / "HrmEmployeeController.java").write_text(
                'package pkg.ctrl;\nimport pkg.vo.*;\n@RequestMapping("/hrm/employee")\npublic class HrmEmployeeController {\n'
                '  private HrmEmployeeService employeeService;\n'
                '  @PostMapping("/create") public CommonResult<Long> create(@RequestBody HrmEmployeeSaveReqVO req) { return success(employeeService.createEmployee(req)); }\n}\n',
                encoding="utf-8",
            )
            (java_base / "svc" / "HrmEmployeeServiceImpl.java").write_text(
                "package pkg.svc;\npublic class HrmEmployeeServiceImpl implements HrmEmployeeService {\n"
                "  public Long createEmployee(HrmEmployeeSaveReqVO req) { sendEmployeeOpenedMessage(req); return 1L; }\n"
                "  private void sendEmployeeOpenedMessage(Object e) { executeAfterCommit(() -> sendEmployeeMessage()); }\n"
                "  private void executeAfterCommit(Runnable r) { r.run(); }\n"
                "  private void sendEmployeeMessage() { notifyMessageSendApi.sendSingleMessageToAdmin(null); }\n}\n",
                encoding="utf-8",
            )
            (java_base / "vo" / "UserSaveReqVO.java").write_text(
                "package pkg.vo;\npublic class UserSaveReqVO {\n"
                "  private Long id;\n  @NotBlank private String username;\n  @NotBlank private String nickname;\n  private String password;\n"
                "  @AssertTrue public boolean isPasswordValid() { return id != null || password != null; }\n}\n",
                encoding="utf-8",
            )
            (java_base / "ctrl" / "UserController.java").write_text(
                'package pkg.ctrl;\nimport pkg.vo.*;\n@RequestMapping("/system/user")\npublic class UserController {\n'
                '  private AdminUserService userService;\n'
                '  @PostMapping("/create") public CommonResult<Long> create(@RequestBody UserSaveReqVO req) { return success(userService.createUser(req)); }\n'
                '  @PutMapping("/update") public CommonResult<Boolean> update(@RequestBody UserSaveReqVO req) { userService.updateUser(req); return success(true); }\n}\n',
                encoding="utf-8",
            )
            (java_base / "svc" / "AdminUserServiceImpl.java").write_text(
                "package pkg.svc;\npublic class AdminUserServiceImpl implements AdminUserService {\n"
                "  private AdminUserMapper userMapper;\n"
                "  public Long createUser(UserSaveReqVO req) { return 1L; }\n"
                "  public void updateUser(UserSaveReqVO req) { userMapper.updateById(null); }\n}\n",
                encoding="utf-8",
            )

            ui_api = root / "ui" / "src" / "api"
            (ui_api / "crm" / "receivable").mkdir(parents=True, exist_ok=True)
            (ui_api / "crm" / "receivable" / "index.ts").write_text(
                "export const getReceivable = async (id: number) => {\n  return await request.get({ url: '/crm/receivable/get?id=' + id })\n}\n"
                "export const createReceivable = async (data: any) => {\n  return await request.post({ url: '/crm/receivable/create', data })\n}\n",
                encoding="utf-8",
            )
            (ui_api / "hrm" / "employee").mkdir(parents=True, exist_ok=True)
            (ui_api / "hrm" / "employee" / "index.ts").write_text(
                "export const createEmployee = async (data: any) => { return await request.post<number>({ url: '/hrm/employee/create', data }) }\n",
                encoding="utf-8",
            )
            ui_views = root / "ui" / "src" / "views"
            (ui_views / "crm" / "receivable").mkdir(parents=True, exist_ok=True)
            (ui_views / "crm" / "receivable" / "ReceivableForm.vue").write_text(
                '<script setup>\nimport * as ReceivableApi from "@/api/crm/receivable"\n'
                'const open = () => { formData.value.ownerUserId = getCurrentUserId() }\n'
                'const submit = async () => { await ReceivableApi.createReceivable(formData.value) }\n</script>\n',
                encoding="utf-8",
            )
            (ui_views / "hrm" / "employee").mkdir(parents=True, exist_ok=True)
            (ui_views / "hrm" / "employee" / "EmployeeForm.vue").write_text(
                '<script setup>\nimport * as EmployeeApi from "@/api/hrm/employee"\n'
                'function createDefaultFormData() {\n  return {\n    name: "",\n    country: "中国",\n    idType: 1,\n    entryStatus: 1,\n    type: 1,\n    probation: 0,\n    deptId: 0\n  }\n}\n'
                'const submit = async () => { await EmployeeApi.createEmployee(formData.value) }\n</script>\n',
                encoding="utf-8",
            )

            docs = {
                "paths": {
                    "/admin-api/crm/contract/page": {"get": {"parameters": [], "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/EmpPage"}}}}}}},
                    "/admin-api/crm/receivable/get": {"get": {"responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/RecvGet"}}}}}}},
                    "/admin-api/crm/receivable/create": {"post": {"tags": ["管理后台 - CRM 回款"], "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/RecvCreate"}}}}, "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultLong"}}}}}}},
                    "/admin-api/hrm/employee/get": {"get": {"responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/HrmEmpGet"}}}}}}},
                    "/admin-api/hrm/employee/create": {"post": {"tags": ["管理后台 - 员工档案"], "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/HrmEmpCreate"}}}}, "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultLong"}}}}}}},
                    "/admin-api/system/user/page": {"get": {"parameters": [], "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/EmpPage"}}}}}}},
                    "/admin-api/system/user/get": {"get": {"responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/UserGet"}}}}}}},
                    "/admin-api/system/user/create": {"post": {"tags": ["管理后台 - 用户"], "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/UserReq"}}}}, "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultLong"}}}}}}},
                    "/admin-api/system/user/update": {"put": {"tags": ["管理后台 - 用户"], "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/UserReq"}}}}, "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultBoolean"}}}}}}},
                },
                "components": {"schemas": {
                    "CommonResultLong": {"type": "object", "properties": {"code": {"type": "integer"}, "data": {"type": "integer"}}},
                    "CommonResultBoolean": {"type": "object", "properties": {"code": {"type": "integer"}, "data": {"type": "boolean"}}},
                    "EmpPage": {"type": "object", "properties": {"data": {"type": "object", "properties": {"list": {"type": "array", "items": {"type": "object"}}}}}},
                    "RecvCreate": {"type": "object", "required": ["contractId", "ownerUserId", "price", "returnTime"], "properties": {
                        "contractId": {"type": "integer", "description": "合同"}, "ownerUserId": {"type": "integer", "description": "负责人"},
                        "price": {"type": "number", "description": "回款金额"}, "returnTime": {"type": "string", "format": "date-time", "description": "回款日期"},
                    }},
                    "RecvGet": {"type": "object", "properties": {"data": {"type": "object", "properties": {
                        "id": {"type": "integer"}, "no": {"type": "string"}, "customerId": {"type": "integer"},
                        "contractId": {"type": "integer"}, "ownerUserId": {"type": "integer"}, "price": {"type": "number"}, "returnTime": {"type": "integer"},
                    }}}},
                    "HrmEmpCreate": {"type": "object", "required": ["name", "entryStatus", "type", "probation"], "properties": {
                        "name": {"type": "string", "description": "姓名"}, "jobNumber": {"type": "string", "description": "工号"},
                        "country": {"type": "string", "description": "国家"}, "idType": {"type": "integer", "description": "证件类型"},
                        "entryStatus": {"type": "integer", "description": "入职状态"}, "type": {"type": "integer", "description": "聘用形式"},
                        "probation": {"type": "integer", "description": "试用期"}, "deptId": {"type": "integer", "description": "部门"},
                    }},
                    "HrmEmpGet": {"type": "object", "properties": {"data": {"type": "object", "properties": {
                        "id": {"type": "integer"}, "name": {"type": "string"}, "jobNumber": {"type": "string"},
                        "country": {"type": "string"}, "idType": {"type": "integer"}, "entryStatus": {"type": "integer"},
                        "type": {"type": "integer"}, "probation": {"type": "integer"}, "deptId": {"type": "integer"}, "status": {"type": "integer"},
                    }}}},
                    "UserReq": {"type": "object", "required": ["username", "nickname"], "properties": {
                        "id": {"type": "integer"}, "username": {"type": "string", "description": "用户名"},
                        "nickname": {"type": "string", "description": "昵称"}, "password": {"type": "string", "description": "密码"},
                    }},
                    "UserGet": {"type": "object", "properties": {"data": {"type": "object", "properties": {
                        "id": {"type": "integer"}, "username": {"type": "string"}, "nickname": {"type": "string"},
                    }}}},
                }},
            }

            class Client(FakeYudaoClient):
                def __init__(self):
                    super().__init__()
                    self.next_id = 500
                    self.records[("crm/contract", 30)] = {"id": 30, "name": "战略合同A", "customerId": 88}
                    self.records[("system/user", 40)] = {"id": 40, "username": "u40", "nickname": "原昵称"}

                def get(self, path: str, **params):
                    if path == "crm/contract/page":
                        return {"total": 1, "list": [copy.deepcopy(self.records[("crm/contract", 30)])]}
                    if path == "crm/permission/list":
                        return [{"userId": 9, "level": 1}]
                    return super().get(path, **params)

                def write_once(self, method: str, path: str, *, body: dict, params=None, operation: str = "", expect_result: str = ""):
                    if path.endswith("/create"):
                        ent = path[:-len("/create")]
                        self.next_id += 1
                        rec = {"id": self.next_id, **copy.deepcopy(body)}
                        if ent == "crm/receivable":
                            rec["customerId"] = 88
                            rec["no"] = f"HK-{self.next_id}"
                        if ent == "hrm/employee":
                            rec["status"] = 1
                        self.records[(ent, self.next_id)] = rec
                        return self.next_id
                    return super().write_once(method, path, body=body, params=params, operation=operation)

            source = YudaoSource(root, release="v-step13-create")
            client = Client()
            tools = native_tools(client, FakeGoalData(docs, source=source))
            create_def = tools.get("create_record")
            update_def = tools.get("update_record")
            port = create_def.handler.port

            # Password create excluded; password update stripped
            self.assertNotIn("system/user", port.create_specs())
            self.assertIn("必填密码", port.excluded_create_reason("system/user"))
            self.assertIsNone(port.update_specs()["system/user"].resolve_field("password"))
            with self.assertRaises(BusinessToolRequestError):
                tools.prepare_mutation("create_record", {"entity": "system/user", "fields": [{"field": "username", "value": "u1"}]}, context=_ctx())

            # D1 actor default on crm/receivable + cross-record copy block
            recv_in = {
                "entity": "crm/receivable",
                "fields": [
                    {"field": "contractId", "value": "战略合同A"},
                    {"field": "price", "value": 5000},
                    {"field": "returnTime", "value": "2026-11-20 10:00:00"},
                ],
            }
            spec_recv = tools.prepare_mutation("create_record", recv_in, context=_ctx())
            self.assertTrue(any("管理员（ID=9）（页面默认值）" in (getattr(d, "value", "") or str(d)) for d in spec_recv.details))
            with self.assertRaises(BusinessToolRequestError):
                create_def.handler.validate_provenance(
                    recv_in, ("按参考合同创建回款",), NS(effect_projection=spec_recv.effect_projection), existing_values={"price": ("5000",)},
                )
            res_recv = tools.execute_mutation("create_record", spec_recv.args, context=_ctx())
            self.assertTrue(res_recv.content["verified"])
            self.assertEqual(client.records[("crm/receivable", 501)]["ownerUserId"], 9)

            # D2/D3 sentinel deptId=0 refused + conditional jobNumber required when entryStatus==1
            with self.assertRaises(BusinessToolRequestError):
                tools.prepare_mutation("create_record", {"entity": "hrm/employee", "fields": [{"field": "name", "value": "新员工"}]}, context=_ctx())
            emp_spec = tools.prepare_mutation(
                "create_record",
                {"entity": "hrm/employee", "fields": [{"field": "name", "value": "新员工"}, {"field": "jobNumber", "value": "E-100"}, {"field": "deptId", "value": "人事部"}]},
                context=_ctx(),
            )
            emp_res = tools.execute_mutation("create_record", emp_spec.args, context=_ctx())
            self.assertTrue(emp_res.content["verified"])
            self.assertEqual(client.records[("hrm/employee", 502)]["country"], "中国")
            self.assertEqual(client.records[("hrm/employee", 502)]["idType"], 1)

            # User update strips optional password & succeeds
            u_spec = tools.prepare_mutation(
                "update_record",
                {"entity": "system/user", "target": "u40", "changes": [{"field": "nickname", "value": "新昵称"}]},
                context=_ctx(),
            )
            u_res = tools.execute_mutation("update_record", u_spec.args, context=_ctx())
            self.assertTrue(u_res.content["verified"])
            self.assertNotIn("password", u_spec.args["payload"])

    def test_fms_composite_readback_oa_file_node_pms_search_and_kb_group_refusal(self):
        class ExtraClient:
            tenant = "1"

            def __init__(self):
                self.calls = []
                self.aux = {10: {"id": 10, "name": "差旅项目", "accountSetId": 7, "auxiliaryTypeId": 3, "status": 0}}
                self.doc_shares = {88: {"id": 5, "documentId": 88, "shareUserIds": [1]}}

            def get(self, path: str, **params):
                self.calls.append((path, dict(params)))
                if path == "system/auth/get-permission-info":
                    return {"user": {"id": 1, "nickname": "管理员"}, "roles": []}
                if path == "fms/config/account-set/simple-list":
                    return [{"id": 7, "name": "主账套"}]
                if path == "fms/config/auxiliary-type/simple-list":
                    assert params.get("accountSetId") == 7
                    return [{"id": 3, "name": "项目"}]
                if path == "fms/config/auxiliary-item/page":
                    assert params.get("accountSetId") == 7 and params.get("auxiliaryTypeId") == 3
                    return {"list": [dict(self.aux[10])]}
                if path == "fms/config/auxiliary-item/get":
                    assert params.get("accountSetId") == 7 and int(params["id"]) == 10
                    return dict(self.aux[10])
                if path == "oa/file-node/page":
                    assert params.get("scope") == "my"
                    return {"list": [{"id": 31, "name": "研发目录", "parentId": 0}]}
                if path == "oa/file-node/get":
                    return {"id": 31, "name": "研发目录", "parentId": 0}
                if path == "oa/file-node/directory-list":
                    return [{"id": 30, "name": "根目录", "parentId": 0}, {"id": 31, "name": "研发目录", "parentId": 0}]
                if path == "pms/kb/document/search-page":
                    return {"list": [{"id": 88, "title": "交付规范"}]}
                if path == "pms/kb/document-share/get":
                    return dict(self.doc_shares[int(params["documentId"])])
                raise AssertionError(f"unexpected GET {path} {params}")

        docs = {
            "paths": {
                "/admin-api/fms/config/account-set/simple-list": {"get": {}},
                "/admin-api/fms/config/auxiliary-type/simple-list": {"get": {}},
                "/admin-api/fms/config/auxiliary-item/page": {
                    "get": {
                        "parameters": [
                            {"name": "accountSetId", "in": "query", "required": True},
                            {"name": "auxiliaryTypeId", "in": "query", "required": True},
                            {"name": "pageNo", "in": "query", "required": True},
                            {"name": "pageSize", "in": "query", "required": True},
                        ]
                    }
                },
                "/admin-api/fms/config/auxiliary-item/get": {
                    "get": {
                        "parameters": [
                            {"name": "accountSetId", "in": "query", "required": True},
                            {"name": "id", "in": "query", "required": True},
                        ],
                        "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/AuxGet"}}}}},
                    }
                },
                "/admin-api/fms/config/auxiliary-item/create": {
                    "post": {
                        "tags": ["辅助核算"],
                        "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/AuxCreate"}}}},
                        "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultLong"}}}}},
                    }
                },
                "/admin-api/oa/file-node/page": {
                    "get": {
                        "parameters": [
                            {"name": "scope", "in": "query", "required": True},
                            {"name": "pageNo", "in": "query", "required": True},
                            {"name": "pageSize", "in": "query", "required": True},
                        ]
                    }
                },
                "/admin-api/oa/file-node/get": {"get": {}},
                "/admin-api/oa/file-node/directory-list": {"get": {}},
                "/admin-api/oa/file-node/update-parent": {
                    "put": {
                        "requestBody": {"content": {"application/json": {"schema": {"properties": {"id": {"type": "integer"}, "parentId": {"type": "integer"}}}}}}
                    }
                },
                "/admin-api/pms/kb/document/search-page": {"get": {}},
                "/admin-api/pms/kb/document-share/get": {"get": {}},
                "/admin-api/pms/kb/document-share/update-member-list": {
                    "put": {
                        "requestBody": {"content": {"application/json": {"schema": {"properties": {"documentId": {"type": "integer"}, "shareUserIds": {"type": "array", "items": {"type": "integer"}}}}}}}
                    }
                },
            },
            "components": {"schemas": {
                "CommonResultLong": {"type": "object", "properties": {"code": {"type": "integer"}, "data": {"type": "integer"}}},
                "AuxCreate": {"type": "object", "properties": {"accountSetId": {"type": "integer"}, "auxiliaryTypeId": {"type": "integer"}, "name": {"type": "string"}}},
                "AuxGet": {"type": "object", "properties": {"data": {"type": "object", "properties": {"id": {"type": "integer"}, "accountSetId": {"type": "integer"}, "auxiliaryTypeId": {"type": "integer"}, "name": {"type": "string"}}}}},
            }},
        }
        client = ExtraClient()
        port = YudaoConventionWritePort(client, FakeGoalData(docs))
        aux_create = port.create_specs()["fms/config/auxiliary-item"]
        # 1. resolve_target via accountSetId + auxiliaryTypeId, then bare read_record hits cached composite_hint
        resolved_aux = port.resolve_target("fms/config/auxiliary-item", "差旅项目（ID=10）", spec=aux_create)
        self.assertEqual(resolved_aux["accountSetId"], 7)
        reread_aux = port.read_record("fms/config/auxiliary-item", 10)
        self.assertEqual(reread_aux["name"], "差旅项目")
        created_aux = port.read_created_record(aux_create, 10, {"accountSetId": 7, "name": "差旅项目"})
        self.assertEqual(created_aux["accountSetId"], 7)

        # 2. oa/file-node resolve_target (scope="my") & ref list (directory-list)
        file_rel = port.relation_specs()["oa/file-node"][0]
        resolved_node = port.resolve_target("oa/file-node", "研发目录（ID=31）", spec=file_rel)
        self.assertEqual(resolved_node["id"], 31)
        lp, _nk, dir_rows, _qp = port._list_ref_rows("oa/file-node")
        self.assertEqual(lp, "oa/file-node/directory-list")
        self.assertEqual([r["id"] for r in dir_rows], [30, 31])

        # 3. pms/kb/document-share resolve_target via search-page
        share_rel = port.relation_specs()["pms/kb/document-share"][0]
        resolved_doc = port.resolve_target("pms/kb/document-share", "交付规范（ID=88）", spec=share_rel)
        self.assertEqual(resolved_doc["documentId"], 88)

        # 4. pms/kb/group refuses both type=1 (ALL) and type=2 (UNGROUPED), allows type=3 (CUSTOM)
        with self.assertRaises(BusinessToolRequestError):
            port.check_record_updatable("pms/kb/group", {"id": 1, "type": 1})
        with self.assertRaises(BusinessToolRequestError):
            port.check_record_updatable("pms/kb/group", {"id": 2, "type": 2})
        port.check_record_updatable("pms/kb/group", {"id": 3, "type": 3})

    def test_b3_fix5_yudao_unavailable_propose_operation_routes_to_compiled_tool(self):
        from web_operation_agent.business.convention_writes import resolve_compiled_write_fallback
        from web_operation_agent.goal.skill_writes import SkillWrites
        from web_operation_agent_yudao.host.application import YudaoApplication

        def _json_req(props, required=None):
            return {"content": {"application/json": {"schema": {"type": "object", "required": list(required or ()), "properties": props}}}}

        def _bool_resp():
            return {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultBoolean"}}}}}

        with tempfile.TemporaryDirectory() as tmp:
            troot = Path(tmp)
            _write_synthetic_release(troot)
            docs = {
                "paths": {
                    "/admin-api/demo/item/get": {"get": {"responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/ItemResp"}}}}}}},
                    "/admin-api/demo/item/update": {
                        "put": {
                            "tags": ["管理后台 - 示例"],
                            "requestBody": _json_req({"id": {"type": "integer"}, "name": {"type": "string"}}, required=["id"]),
                            "responses": _bool_resp(),
                        }
                    },
                },
                "components": {
                    "schemas": {
                        "CommonResultBoolean": {"type": "object", "properties": {"code": {"type": "integer"}, "data": {"type": "boolean"}}},
                        "ItemResp": {"type": "object", "properties": {"data": {"type": "object", "properties": {"id": {"type": "integer"}, "name": {"type": "string"}}}}},
                    }
                },
            }
            app = YudaoApplication("https://app.test", None, docs, client=FakeYudaoClient(), native_writes=True)
            writes = SkillWrites(app, NS(principal=_ctx().principal, mutations_enabled=True))
            defs = writes.available_definitions()
            self.assertEqual(resolve_compiled_write_fallback("demo_item_update", {}, defs), ("demo/item", ("update_record",)))
            msg = app.goal_data.write_route_capability().unavailable_operation_message(
                "demo_item_update",
                entity="demo/item",
                compiled_tools=("update_record",),
            )
            self.assertIn('update_record(entity="demo/item"', msg)
            self.assertNotIn("完成预填并用 then_highlight", msg)

    def test_w0_baseline_companion_methods_and_approval_card_disclosure(self):
        from web_operation_agent.business.compiled_writes import CompiledCreateHandler

        base_safe_methods = (
            "createPermission",
            "lockAccountSet",
            "updateReceivablePlanReceivableId",
            "setAuxiliaryCombinationIds",
            "createSalaryChangeRecord",
            "updateSalaryChangeRecord",
            "updatePurchaseOrderInCount",
            "updatePurchaseOrderReturnCount",
            "updateSaleOrderOutCount",
            "updateSaleOrderReturnCount",
            "updatePurchaseInPaymentPrice",
            "updatePurchaseReturnRefundPrice",
            "updateSaleInReceiptPrice",
            "updateSaleReturnRefundPrice",
        )
        with tempfile.TemporaryDirectory() as tmp:
            troot = Path(tmp)
            _write_synthetic_release(troot)
            mod = troot / "server/yudao-module-work/src/main/java/cn/iocoder/yudao/module/work"
            (mod / "controller/admin/basecomp").mkdir(parents=True, exist_ok=True)
            (mod / "service/basecomp").mkdir(parents=True, exist_ok=True)
            (mod / "dal/dataobject/basecomp").mkdir(parents=True, exist_ok=True)
            (mod / "dal/dataobject/basecomp/BaseCompDO.java").write_text(
                "@TableName(\"base_comp\")\npublic class BaseCompDO { private Long id; private String name; }\n",
                encoding="utf-8",
            )
            svc_fields_lines = "\n".join(f"  private Comp{i}Service comp{i}Service;" for i in range(len(base_safe_methods)))
            svc_methods = []
            paths = {}
            for idx, mname in enumerate(base_safe_methods):
                slug = f"work/basecomp{idx}"
                (mod / f"controller/admin/basecomp/BaseComp{idx}Controller.java").write_text(
                    f"package p;\n@RequestMapping(\"/{slug}\") @RestController public class BaseComp{idx}Controller {{\n"
                    f"  private BaseCompService baseCompService;\n"
                    f"  @PostMapping(\"/create\") public CommonResult<Long> create(@RequestBody BaseCompSaveReqVO reqVO) {{ return success(baseCompService.create{idx}(reqVO)); }}\n"
                    f"}}\n",
                    encoding="utf-8",
                )
                svc_methods.append(
                    f"  public Long create{idx}(BaseCompSaveReqVO reqVO) {{ mapper.insert(null); comp{idx}Service.{mname}(1L); return 1L; }}\n"
                )
                paths[f"/admin-api/{slug}/get"] = {"get": {"responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/BaseResp"}}}}}}}
                paths[f"/admin-api/{slug}/create"] = {
                    "post": {
                        "tags": [f"管理后台 - {slug}"],
                        "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/BaseCompSaveReqVO"}}}},
                        "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultLong"}}}}},
                    }
                }
            (mod / "service/basecomp/BaseCompServiceImpl.java").write_text(
                "public class BaseCompServiceImpl implements BaseCompService {\n"
                "  private BaseCompMapper mapper;\n"
                + svc_fields_lines + "\n" + "".join(svc_methods) + "}\n",
                encoding="utf-8",
            )
            docs = {
                "paths": paths,
                "components": {
                    "schemas": {
                        "CommonResultLong": {"type": "object", "properties": {"code": {"type": "integer"}, "data": {"type": "integer"}}},
                        "BaseResp": {"type": "object", "properties": {"data": {"type": "object", "properties": {"id": {"type": "integer"}, "name": {"type": "string"}}}}},
                        "BaseCompSaveReqVO": {"type": "object", "required": ["name"], "properties": {"id": {"type": "integer"}, "name": {"type": "string"}}},
                    }
                },
            }
            port = YudaoConventionWritePort(FakeYudaoClient(), FakeGoalData(docs, source=YudaoSource(troot, release="v-w0-base18")))
            creates = port.create_specs()
            for idx, mname in enumerate(base_safe_methods):
                slug = f"work/basecomp{idx}"
                self.assertIn(slug, creates, f"{mname} should remain admitted")
                self.assertTrue(creates[slug].side_effects, f"{mname} should disclose companion write")
            handler = CompiledCreateHandler(port)
            prop = handler.prepare({"entity": "work/basecomp0", "fields": [{"field": "name", "value": "测试单"}]}, context=_ctx())
            self.assertTrue(any(d.kind == "side_effect" and d.label.startswith("伴生写入") for d in prop.details))

    def test_w0_verify_companion_readback_outcomes(self):
        from web_operation_agent.business.errors import BusinessMutationIndeterminate
        from web_operation_agent_yudao.reads.client import YudaoReadRefused

        class ReadbackClient(FakeYudaoClient):
            def __init__(self, mode: str):
                super().__init__()
                self.mode = mode

            def get(self, path: str, **params):
                if path == "crm/contact/list":
                    if self.mode == "ok":
                        return [{"id": 501, "businessId": params.get("businessId")}]
                    if self.mode == "empty":
                        return []
                    if self.mode == "403":
                        raise YudaoReadRefused("无权限", code=403)
                    if self.mode == "500":
                        raise YudaoReadRefused("服务器内部错误", code=500)
                return super().get(path, **params)

        with tempfile.TemporaryDirectory() as tmp:
            troot = Path(tmp)
            _write_synthetic_release(troot)
            docs = {
                "paths": {
                    "/admin-api/crm/contact/list": {"get": {"responses": {"200": {"content": {"*/*": {"schema": {"type": "array"}}}}}}},
                },
                "components": {"schemas": {}},
            }
            spec = NS(entity="crm/business")
            uncond_se = [{"target": "crm_contact_business", "action": "新增伴生记录（insertBatch）", "readback_entity": "crm/contact", "readback_query_field": "businessId", "condition": ""}]
            cond_se = [{"target": "crm_contact_business", "action": "新增伴生记录（insertBatch）", "readback_entity": "crm/contact", "readback_query_field": "businessId", "condition": "按条件触发"}]
            no_ep_se = [{"target": "work_log", "action": "新增伴生记录（insert）", "readback_entity": "", "readback_query_field": "", "condition": ""}]

            src = YudaoSource(troot, release="v-w0-rb")
            # 1. verified=True
            port_ok = YudaoConventionWritePort(ReadbackClient("ok"), FakeGoalData(docs, source=src))
            res_ok = port_ok.verify_companion_readback(spec, 88, {}, before_record=None, after_record={"id": 88}, side_effects=uncond_se)
            self.assertTrue(res_ok[0]["verified"])
            # 2. unconditional insert empty -> BusinessMutationIndeterminate
            port_empty = YudaoConventionWritePort(ReadbackClient("empty"), FakeGoalData(docs, source=src))
            with self.assertRaises(BusinessMutationIndeterminate):
                port_empty.verify_companion_readback(spec, 88, {}, before_record=None, after_record={"id": 88}, side_effects=uncond_se)
            # 3. conditional / update companion returning 0 rows -> verified=False with honest note (W0 §6 Item 4)
            res_cond = port_empty.verify_companion_readback(spec, 88, {}, before_record=None, after_record={"id": 88}, side_effects=cond_se)
            self.assertFalse(res_cond[0]["verified"])
            self.assertIn("写后未核验", res_cond[0]["note"])
            # 4. 500 error -> BusinessMutationIndeterminate
            port_500 = YudaoConventionWritePort(ReadbackClient("500"), FakeGoalData(docs, source=src))
            with self.assertRaises(BusinessMutationIndeterminate):
                port_500.verify_companion_readback(spec, 88, {}, before_record=None, after_record={"id": 88}, side_effects=uncond_se)
            # 5. 403 -> verified=False with honest note
            port_403 = YudaoConventionWritePort(ReadbackClient("403"), FakeGoalData(docs, source=src))
            res_403 = port_403.verify_companion_readback(spec, 88, {}, before_record=None, after_record={"id": 88}, side_effects=uncond_se)
            self.assertFalse(res_403[0]["verified"])
            self.assertIn("写后未核验", res_403[0]["note"])
            # 6. No read endpoint -> verified=False with honest note
            res_noep = port_ok.verify_companion_readback(spec, 88, {}, before_record=None, after_record={"id": 88}, side_effects=no_ep_se)
            self.assertFalse(res_noep[0]["verified"])
            self.assertIn("写后未核验", res_noep[0]["note"])

    def test_w0_r4_recheck_bindings_project_scope_refusal_and_empty_simple_list_fallback(self):
        from web_operation_agent.business.errors import BusinessMutationRefusedError
        from web_operation_agent_yudao.reads.client import YudaoReadRefused

        class R4Client(FakeYudaoClient):
            tenant = "1"

            def __init__(self):
                super().__init__()
                self.fail_recheck = False

            def get(self, path: str, **params):
                if path == "pms/pm/project/page":
                    return {"list": [{"id": 12, "name": "交付项目"}]}
                if path == "pms/pm/work-item/page":
                    if self.fail_recheck or "projectId" not in params:
                        raise YudaoReadRefused("项目编号不能为空", code=400)
                    return {"list": [{"id": 301, "name": "联调任务"}]} if params["projectId"] == 12 else {"list": []}
                if path == "mes/pro/route/simple-list":
                    return []
                if path == "mes/pro/route/page":
                    return {"list": [{"id": 6, "name": "标准路线", "status": 1}]}
                return super().get(path, **params)

        with tempfile.TemporaryDirectory() as tmp:
            troot = Path(tmp)
            _write_synthetic_release(troot)
            docs = {
                "paths": {
                    "/admin-api/pms/pm/project/page": {"get": {"parameters": [], "responses": {"200": {"content": {"*/*": {"schema": {"type": "object"}}}}}}},
                    "/admin-api/pms/pm/work-item/page": {"get": {"parameters": [{"name": "projectId", "in": "query", "required": False, "schema": {"type": "integer"}}], "responses": {"200": {"content": {"*/*": {"schema": {"type": "object"}}}}}}},
                    "/admin-api/mes/pro/route/simple-list": {"get": {"parameters": [], "responses": {"200": {"content": {"*/*": {"schema": {"type": "array"}}}}}}},
                    "/admin-api/mes/pro/route/page": {"get": {"parameters": [{"name": "pageNo", "in": "query", "required": False, "schema": {"type": "integer"}}, {"name": "pageSize", "in": "query", "required": False, "schema": {"type": "integer"}}], "responses": {"200": {"content": {"*/*": {"schema": {"type": "object"}}}}}}},
                },
                "components": {"schemas": {}},
            }
            client = R4Client()
            port = YudaoConventionWritePort(client, FakeGoalData(docs, source=YudaoSource(troot, release="v-w0-r4")))

            wi_id, wi_lbl, wi_bind = port._resolve_single_ref("pms/pm/work-item", "联调任务（ID=301）")
            self.assertEqual(wi_id, 301)
            self.assertEqual(wi_lbl, "联调任务")
            self.assertEqual(wi_bind["query_params"].get("projectId"), 12)
            port.recheck_bindings([wi_bind], actor_id="1")

            client.fail_recheck = True
            with self.assertRaises(BusinessMutationRefusedError):
                port.recheck_bindings([wi_bind], actor_id="1")

            r_list_path, _, routes, r_qp = port._list_ref_rows("mes/pro/route")
            self.assertEqual(r_list_path, "mes/pro/route/page")
            self.assertEqual([r["id"] for r in routes], [6])
            self.assertEqual(r_qp, {"pageNo": 1, "pageSize": 100})
            rt_id, rt_lbl, rt_bind = port._resolve_single_ref("mes/pro/route", "标准路线（ID=6）")
            self.assertEqual((rt_id, rt_lbl, rt_bind["list_path"]), (6, "标准路线", "mes/pro/route/page"))
            port.recheck_bindings([rt_bind], actor_id="1")

    def test_s1_step2_compiler_exclusions_destructive_delete_derived_display_and_readback(self):
        from web_operation_agent.business.compiled_writes import CompiledCreateHandler
        from web_operation_agent.business.convention_writes import (
            ConventionUpdateHandler,
            WRITE_PORT_OPTIONAL,
            write_capabilities_of,
        )
        from web_operation_agent.business.errors import BusinessMutationIndeterminate, BusinessMutationRefusedError, BusinessToolRequestError
        from web_operation_agent.business.tools.contracts import BusinessMutationProposal

        with tempfile.TemporaryDirectory() as tmp:
            troot = Path(tmp)
            _write_synthetic_release(troot)
            mod = troot / "server/yudao-module-demo/src/main/java/cn/iocoder/yudao/module/demo"
            for sub in (
                "controller/admin/cfg", "controller/admin/card", "controller/admin/rule", "controller/admin/ruleline",
                "controller/admin/tpl", "controller/admin/tplpage", "controller/admin/seal", "controller/admin/wh",
                "controller/admin/plan", "controller/admin/pay", "controller/admin/schedule",
                "service/cfg", "service/card", "service/rule", "service/ruleline",
                "service/tpl", "service/tplpage", "service/seal", "service/wh",
                "service/plan", "service/pay", "service/schedule",
            ):
                (mod / sub).mkdir(parents=True, exist_ok=True)

            # 1) W0 §6 Item 1: singleton validateNotExists excluded; non-tx cross-FK confirmed + companion excluded
            (mod / "controller/admin/cfg/DemoCfgController.java").write_text(
                "@RequestMapping(\"/demo/cfg\")\npublic class DemoCfgController {\n"
                "  private DemoCfgService cfgService;\n"
                "  @PostMapping(\"/create\") public CommonResult<Long> createCfg(@RequestBody DemoCfgReqVO reqVO) { return success(cfgService.createCfg(reqVO)); }\n"
                "  @GetMapping(\"/get\") public CommonResult<DemoCfgRespVO> getCfg() { return null; }\n"
                "}\n", encoding="utf-8",
            )
            (mod / "service/cfg/DemoCfgServiceImpl.java").write_text(
                "public class DemoCfgServiceImpl implements DemoCfgService {\n"
                "  private DemoCfgMapper cfgMapper;\n"
                "  public Long createCfg(DemoCfgReqVO reqVO) {\n"
                "    validateCfgNotExists();\n"
                "    cfgMapper.insert(BeanUtils.toBean(reqVO, DemoCfgDO.class));\n"
                "    return 1L;\n"
                "  }\n"
                "  private void validateCfgNotExists() {}\n"
                "}\n", encoding="utf-8",
            )
            (mod / "controller/admin/card/DemoCardController.java").write_text(
                "@RequestMapping(\"/demo/card\")\npublic class DemoCardController {\n"
                "  private DemoCardService cardService;\n"
                "  @PostMapping(\"/create\") public CommonResult<Long> createCard(@RequestBody DemoCardReqVO reqVO) { return success(cardService.createCard(reqVO)); }\n"
                "  @GetMapping(\"/get\") public CommonResult<DemoCardRespVO> getCard(@RequestParam(\"id\") Long id) { return null; }\n"
                "}\n", encoding="utf-8",
            )
            (mod / "service/card/DemoCardServiceImpl.java").write_text(
                "public class DemoCardServiceImpl implements DemoCardService {\n"
                "  private DemoCardMapper cardMapper;\n"
                "  private DemoOrderService orderService;\n"
                "  private DemoBarcodeService barcodeService;\n"
                "  public Long createCard(DemoCardReqVO reqVO) {\n"
                "    DemoOrderDO ord = orderService.validateOrderConfirmed(reqVO.getOrderId());\n"
                "    if (ObjUtil.notEqual(ord.getProductId(), reqVO.getItemId())) { throw exception(1); }\n"
                "    DemoCardDO card = BeanUtils.toBean(reqVO, DemoCardDO.class);\n"
                "    cardMapper.insert(card);\n"
                "    barcodeService.autoGenerateBarcode(\"CARD\", card.getId());\n"
                "    return card.getId();\n"
                "  }\n"
                "}\n", encoding="utf-8",
            )

            # 2) W0 §6 Item 2 + Item 17: conditional destructive delete with live readback vs unsafe unconditional delete
            (mod / "controller/admin/rule/DemoRuleController.java").write_text(
                "@RequestMapping(\"/demo/rule\")\npublic class DemoRuleController {\n"
                "  private DemoRuleService ruleService;\n"
                "  @PutMapping(\"/update\") public CommonResult<Boolean> updateRule(@RequestBody DemoRuleReqVO reqVO) { ruleService.updateRule(reqVO); return success(true); }\n"
                "  @GetMapping(\"/get\") public CommonResult<DemoRuleRespVO> getRule(@RequestParam(\"id\") Long id) { return null; }\n"
                "}\n", encoding="utf-8",
            )
            (mod / "controller/admin/ruleline/DemoRuleLineController.java").write_text(
                "@RequestMapping(\"/demo/rule-line\")\npublic class DemoRuleLineController {\n"
                "  private DemoRuleLineService ruleLineService;\n"
                "  @GetMapping(\"/list-by-rule-id\") public CommonResult<List<DemoRuleLineRespVO>> list(@RequestParam(\"ruleId\") Long ruleId) { return success(ruleLineService.getList(ruleId)); }\n"
                "  @GetMapping(\"/page\") public CommonResult<Object> page() { return success(ruleLineService.getPage()); }\n"
                "}\n", encoding="utf-8",
            )
            (mod / "service/rule/DemoRuleServiceImpl.java").write_text(
                "public class DemoRuleServiceImpl implements DemoRuleService {\n"
                "  private DemoRuleMapper ruleMapper;\n"
                "  private DemoRuleLineService ruleLineService;\n"
                "  @Transactional(rollbackFor = Exception.class)\n"
                "  public void updateRule(DemoRuleReqVO reqVO) {\n"
                "    DemoRuleDO exist = ruleMapper.selectById(reqVO.getId());\n"
                "    boolean schemeChanged = ObjUtil.notEqual(exist.getSchemeId(), reqVO.getSchemeId());\n"
                "    if (schemeChanged) {\n"
                "      ruleLineService.generateLines(reqVO.getId(), false);\n"
                "    }\n"
                "    ruleMapper.updateById(BeanUtils.toBean(reqVO, DemoRuleDO.class));\n"
                "  }\n"
                "}\n", encoding="utf-8",
            )
            (mod / "service/ruleline/DemoRuleLineServiceImpl.java").write_text(
                "public class DemoRuleLineServiceImpl implements DemoRuleLineService {\n"
                "  private DemoRuleLineMapper ruleLineMapper;\n"
                "  public void generateLines(Long ruleId, boolean isCreate) {\n"
                "    if (!isCreate) { ruleLineMapper.deleteByRuleId(ruleId); }\n"
                "    ruleLineMapper.insertBatch(null);\n"
                "  }\n"
                "}\n", encoding="utf-8",
            )

            # Unsafe unconditional delete WITHOUT readback endpoint -> must fail closed at compile time
            (mod / "controller/admin/wh/DemoBadUpdController.java").write_text(
                "@RequestMapping(\"/demo/bad-upd\")\npublic class DemoBadUpdController {\n"
                "  private DemoBadUpdService badUpdService;\n"
                "  @PutMapping(\"/update\") public CommonResult<Boolean> updateBad(@RequestBody DemoRuleReqVO reqVO) { badUpdService.updateBad(reqVO); return success(true); }\n"
                "  @GetMapping(\"/get\") public CommonResult<DemoRuleRespVO> getBad(@RequestParam(\"id\") Long id) { return null; }\n"
                "}\n", encoding="utf-8",
            )
            (mod / "service/wh/DemoBadUpdServiceImpl.java").write_text(
                "public class DemoBadUpdServiceImpl implements DemoBadUpdService {\n"
                "  private DemoBadUpdMapper badUpdMapper;\n"
                "  private DemoUnknownLineMapper unknownLineMapper;\n"
                "  public void updateBad(DemoRuleReqVO reqVO) {\n"
                "    unknownLineMapper.deleteByRuleId(reqVO.getId());\n"
                "    badUpdMapper.updateById(BeanUtils.toBean(reqVO, DemoRuleDO.class));\n"
                "  }\n"
                "}\n", encoding="utf-8",
            )

            # 3) w0-05: get-property companion readback & crm/receivable style payload:planId + expectField
            (mod / "controller/admin/tpl/DemoTplController.java").write_text(
                "@RequestMapping(\"/demo/tpl\")\npublic class DemoTplController {\n"
                "  private DemoTplService tplService;\n"
                "  @PostMapping(\"/create\") public CommonResult<Long> createTpl(@RequestBody DemoTplReqVO reqVO) { return success(tplService.createTpl(reqVO)); }\n"
                "  @GetMapping(\"/get\") public CommonResult<DemoTplRespVO> getTpl(@RequestParam(\"id\") Long id) { return null; }\n"
                "  @GetMapping(\"/get-property\") public CommonResult<DemoTplPropRespVO> getProperty(@RequestParam(\"id\") Long id) { return null; }\n"
                "}\n", encoding="utf-8",
            )
            (mod / "controller/admin/tplpage/DemoTplPageController.java").write_text(
                "@RequestMapping(\"/demo/tpl-page\")\npublic class DemoTplPageController {\n"
                "  private DemoTplPageService tplPageService;\n"
                "  @GetMapping(\"/list\") public CommonResult<List<Object>> list(@RequestParam(\"ids\") String ids) { return success(tplPageService.getList(ids)); }\n"
                "}\n", encoding="utf-8",
            )
            (mod / "service/tpl/DemoTplServiceImpl.java").write_text(
                "public class DemoTplServiceImpl implements DemoTplService {\n"
                "  private DemoTplMapper tplMapper;\n"
                "  private DemoTplPageService tplPageService;\n"
                "  public Long createTpl(DemoTplReqVO reqVO) {\n"
                "    DemoTplDO t = BeanUtils.toBean(reqVO, DemoTplDO.class);\n"
                "    tplMapper.insert(t);\n"
                "    tplPageService.createDefaultPage(t.getId());\n"
                "    return t.getId();\n"
                "  }\n"
                "}\n", encoding="utf-8",
            )
            (mod / "service/tplpage/DemoTplPageServiceImpl.java").write_text(
                "public class DemoTplPageServiceImpl implements DemoTplPageService {\n"
                "  private DemoTplPageMapper tplPageMapper;\n"
                "  public void createDefaultPage(Long tplId) { tplPageMapper.insert(null); }\n"
                "}\n", encoding="utf-8",
            )
            (mod / "controller/admin/pay/DemoPayController.java").write_text(
                "@RequestMapping(\"/demo/pay\")\npublic class DemoPayController {\n"
                "  private DemoPayService payService;\n"
                "  @PostMapping(\"/create\") public CommonResult<Long> createPay(@RequestBody DemoPayReqVO reqVO) { return success(payService.createPay(reqVO)); }\n"
                "  @GetMapping(\"/get\") public CommonResult<DemoPayRespVO> getPay(@RequestParam(\"id\") Long id) { return null; }\n"
                "}\n", encoding="utf-8",
            )
            (mod / "controller/admin/plan/DemoPlanController.java").write_text(
                "@RequestMapping(\"/demo/plan\")\npublic class DemoPlanController {\n"
                "  private DemoPlanService planService;\n"
                "  @GetMapping(\"/get\") public CommonResult<DemoPlanRespVO> getPlan(@RequestParam(\"id\") Long id) { return success(planService.getPlan(id)); }\n"
                "  @GetMapping(\"/page\") public CommonResult<Object> page() { return success(planService.getPage()); }\n"
                "}\n", encoding="utf-8",
            )
            (mod / "service/pay/DemoPayServiceImpl.java").write_text(
                "public class DemoPayServiceImpl implements DemoPayService {\n"
                "  private DemoPayMapper payMapper;\n"
                "  private DemoPlanService planService;\n"
                "  public Long createPay(DemoPayReqVO reqVO) {\n"
                "    DemoPayDO p = BeanUtils.toBean(reqVO, DemoPayDO.class);\n"
                "    payMapper.insert(p);\n"
                "    if (reqVO.getPlanId() != null) { planService.bindPayId(reqVO.getPlanId(), p.getId()); }\n"
                "    return p.getId();\n"
                "  }\n"
                "}\n", encoding="utf-8",
            )
            (mod / "service/plan/DemoPlanServiceImpl.java").write_text(
                "public class DemoPlanServiceImpl implements DemoPlanService {\n"
                "  private DemoPlanMapper planMapper;\n"
                "  public void bindPayId(Long id, Long payId) {\n"
                "    planMapper.updateById(new DemoPlanDO().setId(id).setPayId(payId));\n"
                "  }\n"
                "}\n", encoding="utf-8",
            )

            # 4) w0-12: derived display fields (`keeperUserId` -> `keeperName`) + boolean `frozen`
            (mod / "controller/admin/seal/DemoSealController.java").write_text(
                "@RequestMapping(\"/demo/seal\")\npublic class DemoSealController {\n"
                "  private DemoSealService sealService;\n"
                "  @PutMapping(\"/update\") public CommonResult<Boolean> updateSeal(@RequestBody DemoSealReqVO reqVO) { sealService.updateSeal(reqVO); return success(true); }\n"
                "  @GetMapping(\"/get\") public CommonResult<DemoSealRespVO> getSeal(@RequestParam(\"id\") Long id) { return null; }\n"
                "}\n", encoding="utf-8",
            )
            (mod / "service/seal/DemoSealServiceImpl.java").write_text(
                "public class DemoSealServiceImpl implements DemoSealService {\n"
                "  private DemoSealMapper sealMapper;\n"
                "  public void updateSeal(DemoSealReqVO reqVO) { sealMapper.updateById(BeanUtils.toBean(reqVO, DemoSealDO.class)); }\n"
                "}\n", encoding="utf-8",
            )

            class S1Client(FakeYudaoClient):
                tenant = "1"

                def __init__(self):
                    super().__init__()
                    self.rule = {"id": 10, "name": "规则A", "schemeId": 1, "remark": "旧"}
                    self.rule_lines = [{"id": 101}, {"id": 102}, {"id": 103}]
                    self.seal = {"id": 20, "name": "公章1", "keeperUserId": 5, "keeperName": "张三", "frozen": True}
                    self.schedule = {"id": 30, "title": "周会", "participantUserIds": [101, 102, 103]}
                    self.plans = {9: {"id": 9, "name": "Plan-9", "payId": None}}
                    self.fail_lines = False

                def get(self, path: str, **params):
                    if path == "demo/rule/get":
                        return dict(self.rule)
                    if path == "demo/rule/page":
                        return {"list": [dict(self.rule)]}
                    if path == "demo/rule-line/list-by-rule-id":
                        if self.fail_lines:
                            from web_operation_agent_yudao.reads.client import YudaoReadRefused
                            raise YudaoReadRefused("denied", code=403)
                        return list(self.rule_lines)
                    if path == "demo/tpl/get":
                        return {"id": 7, "name": "Tpl-1"}
                    if path == "demo/tpl/get-property":
                        return {"id": 7, "name": "Tpl-1", "pages": [{"id": 71, "name": "首页"}, {"id": 72, "name": "我的"}]}
                    if path == "demo/plan/get":
                        return dict(self.plans[int(params["id"])])
                    if path == "demo/plan/page":
                        return {"list": list(self.plans.values())}
                    if path == "demo/seal/get":
                        return dict(self.seal)
                    if path == "demo/seal/page":
                        return {"list": [dict(self.seal)]}
                    if path == "system/user/simple-list":
                        return [{"id": 5, "nickname": "张三"}, {"id": 6, "nickname": "李四"}]
                    if path == "system/user/page":
                        return {"list": [{"id": 5, "nickname": "张三"}, {"id": 6, "nickname": "李四"}]}
                    return super().get(path, **params)

                def write_once(self, method: str, path: str, *, body=None, **_kw):
                    if path == "demo/rule/update":
                        old_s = self.rule["schemeId"]
                        self.rule.update(body or {})
                        if self.rule["schemeId"] != old_s:
                            self.rule_lines = [{"id": 201}]
                        return True
                    if path == "demo/tpl/create":
                        return 7
                    if path == "demo/pay/create":
                        if (body or {}).get("planId"):
                            self.plans[int(body["planId"])]["payId"] = 55
                        return 55
                    if path == "demo/seal/update":
                        self.seal.update(body or {})
                        if self.seal.get("keeperUserId") == 6:
                            self.seal["keeperName"] = "李四"
                        return True
                    return super().write_once(method, path, body=body)

            docs = {
                "paths": {
                    "/admin-api/demo/cfg/create": {"post": {"requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/CfgReq"}}}}, "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultLong"}}}}}}},
                    "/admin-api/demo/cfg/get": {"get": {"parameters": [], "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CfgResp"}}}}}}},
                    "/admin-api/demo/card/create": {"post": {"requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/CardReq"}}}}, "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultLong"}}}}}}},
                    "/admin-api/demo/card/get": {"get": {"parameters": [{"name": "id", "in": "query", "required": True}], "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CardResp"}}}}}}},
                    "/admin-api/demo/rule/update": {"put": {"requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/RuleReq"}}}}, "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultBoolean"}}}}}}},
                    "/admin-api/demo/rule/get": {"get": {"parameters": [{"name": "id", "in": "query", "required": True}], "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/RuleResp"}}}}}}},
                    "/admin-api/demo/rule/page": {"get": {"parameters": [], "responses": {"200": {"content": {"*/*": {"schema": {"type": "object"}}}}}}},
                    "/admin-api/demo/rule-line/list-by-rule-id": {"get": {"parameters": [{"name": "ruleId", "in": "query", "required": True}], "responses": {"200": {"content": {"*/*": {"schema": {"type": "array"}}}}}}},
                    "/admin-api/demo/rule-line/page": {"get": {"parameters": [], "responses": {"200": {"content": {"*/*": {"schema": {"type": "object"}}}}}}},
                    "/admin-api/demo/bad-upd/update": {"put": {"requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/RuleReq"}}}}, "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultBoolean"}}}}}}},
                    "/admin-api/demo/bad-upd/get": {"get": {"parameters": [{"name": "id", "in": "query", "required": True}], "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/RuleResp"}}}}}}},
                    "/admin-api/demo/tpl/create": {"post": {"requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/TplReq"}}}}, "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultLong"}}}}}}},
                    "/admin-api/demo/tpl/get": {"get": {"parameters": [{"name": "id", "in": "query", "required": True}], "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/TplResp"}}}}}}},
                    "/admin-api/demo/tpl/get-property": {"get": {"parameters": [{"name": "id", "in": "query", "required": True}], "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/TplPropResp"}}}}}}},
                    "/admin-api/demo/tpl-page/list": {"get": {"parameters": [{"name": "ids", "in": "query", "required": True}], "responses": {"200": {"content": {"*/*": {"schema": {"type": "array"}}}}}}},
                    "/admin-api/demo/pay/create": {"post": {"requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/PayReq"}}}}, "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultLong"}}}}}}},
                    "/admin-api/demo/pay/get": {"get": {"parameters": [{"name": "id", "in": "query", "required": True}], "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/PayResp"}}}}}}},
                    "/admin-api/demo/plan/get": {"get": {"parameters": [{"name": "id", "in": "query", "required": True}], "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/PlanResp"}}}}}}},
                    "/admin-api/demo/plan/page": {"get": {"parameters": [], "responses": {"200": {"content": {"*/*": {"schema": {"type": "object"}}}}}}},
                    "/admin-api/demo/seal/update": {"put": {"requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/SealReq"}}}}, "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultBoolean"}}}}}}},
                    "/admin-api/demo/seal/get": {"get": {"parameters": [{"name": "id", "in": "query", "required": True}], "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/SealResp"}}}}}}},
                    "/admin-api/demo/seal/page": {"get": {"parameters": [], "responses": {"200": {"content": {"*/*": {"schema": {"type": "object"}}}}}}},
                    "/admin-api/system/user/simple-list": {"get": {"parameters": [], "responses": {"200": {"content": {"*/*": {"schema": {"type": "array"}}}}}}},
                    "/admin-api/system/user/page": {"get": {"parameters": [], "responses": {"200": {"content": {"*/*": {"schema": {"type": "object"}}}}}}},
                },
                "components": {
                    "schemas": {
                        "CommonResultLong": {"type": "object"},
                        "CommonResultBoolean": {"type": "object"},
                        "CfgReq": {"type": "object", "required": ["name"], "properties": {"name": {"type": "string"}}},
                        "CfgResp": {"type": "object", "properties": {"data": {"type": "object", "properties": {"id": {"type": "integer"}, "name": {"type": "string"}}}}},
                        "CardReq": {"type": "object", "required": ["orderId", "itemId"], "properties": {"orderId": {"type": "integer"}, "itemId": {"type": "integer"}}},
                        "CardResp": {"type": "object", "properties": {"data": {"type": "object", "properties": {"id": {"type": "integer"}, "orderId": {"type": "integer"}, "itemId": {"type": "integer"}}}}},
                        "RuleReq": {"type": "object", "required": ["id", "name"], "properties": {"id": {"type": "integer"}, "name": {"type": "string"}, "schemeId": {"type": "integer"}, "remark": {"type": "string"}}},
                        "RuleResp": {"type": "object", "properties": {"data": {"type": "object", "properties": {"id": {"type": "integer"}, "name": {"type": "string"}, "schemeId": {"type": "integer"}, "remark": {"type": "string"}}}}},
                        "TplReq": {"type": "object", "required": ["name"], "properties": {"name": {"type": "string"}}},
                        "TplResp": {"type": "object", "properties": {"data": {"type": "object", "properties": {"id": {"type": "integer"}, "name": {"type": "string"}}}}},
                        "TplPropResp": {"type": "object", "properties": {"data": {"type": "object", "properties": {"id": {"type": "integer"}, "pages": {"type": "array", "items": {"type": "object"}}}}}},
                        "PayReq": {"type": "object", "required": ["code"], "properties": {"code": {"type": "string"}, "planId": {"type": "integer"}}},
                        "PayResp": {"type": "object", "properties": {"data": {"type": "object", "properties": {"id": {"type": "integer"}, "code": {"type": "string"}, "planId": {"type": "integer"}}}}},
                        "PlanResp": {"type": "object", "properties": {"data": {"type": "object", "properties": {"id": {"type": "integer"}, "name": {"type": "string"}, "payId": {"type": "integer"}}}}},
                        "SealReq": {"type": "object", "required": ["id", "name"], "properties": {"id": {"type": "integer"}, "name": {"type": "string"}, "keeperUserId": {"type": "integer"}, "frozen": {"type": "boolean", "description": "是否冻结"}}},
                        "SealResp": {"type": "object", "properties": {"data": {"type": "object", "properties": {"id": {"type": "integer"}, "name": {"type": "string"}, "keeperUserId": {"type": "integer"}, "keeperName": {"type": "string"}, "frozen": {"type": "boolean"}}}}},
                    }
                },
            }

            client = S1Client()
            port = YudaoConventionWritePort(client, FakeGoalData(docs, source=YudaoSource(troot, release="v-s1-step2")))
            self.assertEqual(write_capabilities_of(port), WRITE_PORT_OPTIONAL)

            creates = port.create_specs()
            updates = port.update_specs()
            self.assertNotIn("demo/cfg", creates)
            self.assertNotIn("demo/card", creates)
            self.assertNotIn("demo/bad-upd", updates)
            self.assertIn("demo/rule", updates)
            self.assertIn("demo/tpl", creates)
            self.assertIn("demo/pay", creates)
            self.assertIn("demo/seal", updates)

            # w0-05 get-property readback -> verified=True
            tpl_se = creates["demo/tpl"].side_effects[0]
            self.assertEqual((tpl_se.readback_entity, tpl_se.readback_query_field), ("get-property:demo/tpl", "id"))
            tpl_rb = port.verify_companion_readback(creates["demo/tpl"], 7, {}, before_record=None, after_record={"id": 7}, side_effects=[tpl_se.to_dict()])
            self.assertTrue(tpl_rb[0]["verified"])

            # crm/receivable style payload:planId + readback_expect_field="payId"
            pay_se = creates["demo/pay"].side_effects[0]
            self.assertEqual((pay_se.readback_entity, pay_se.readback_query_field, pay_se.readback_expect_field), ("demo/plan", "payload:planId", "payId"))
            pay_handler = CompiledCreateHandler(port)
            pay_mut = pay_handler.prepare({"entity": "demo/pay", "fields": [{"field": "code", "value": "P-1"}, {"field": "planId", "value": "Plan-9（ID=9）"}]}, context=_ctx())
            client.write_once("POST", "demo/pay/create", body=pay_mut.args["payload"])
            pay_rb = port.verify_companion_readback(creates["demo/pay"], 55, pay_mut.args["payload"], before_record=None, after_record={"id": 55}, side_effects=pay_mut.args["side_effects"])
            self.assertTrue(pay_rb[0]["verified"])

            # Item 17: conditional destructive delete admits non-triggering update, discloses count on triggering update, refuses drift, fails closed on unreadable count
            rule_handler = ConventionUpdateHandler(port)
            mut_safe = rule_handler.prepare({"entity": "demo/rule", "target": "规则A（ID=10）", "changes": [{"field": "remark", "value": "只改备注"}]}, context=_ctx())
            self.assertIn("本次未触发", "\n".join(d.text for d in mut_safe.details if d.kind == "side_effect"))
            res_safe = rule_handler.dispatch(mut_safe.args, context=_ctx())
            self.assertTrue(res_safe.content["verified"])

            mut_trig = rule_handler.prepare({"entity": "demo/rule", "target": "规则A（ID=10）", "changes": [{"field": "schemeId", "value": 2}]}, context=_ctx())
            self.assertIn("受影响 3 条记录", "\n".join(d.text for d in mut_trig.details if d.kind == "side_effect"))
            res_trig = rule_handler.dispatch(mut_trig.args, context=_ctx())
            self.assertTrue(res_trig.content["verified"])

            mut_drift = rule_handler.prepare({"entity": "demo/rule", "target": "规则A（ID=10）", "changes": [{"field": "schemeId", "value": 3}]}, context=_ctx())
            client.rule_lines = [{"id": 999}, {"id": 1000}]
            with self.assertRaises(BusinessMutationRefusedError):
                rule_handler.dispatch(mut_drift.args, context=_ctx())

            client.fail_lines = True
            with self.assertRaises(BusinessToolRequestError):
                rule_handler.prepare({"entity": "demo/rule", "target": "规则A（ID=10）", "changes": [{"field": "schemeId", "value": 4}]}, context=_ctx())

            # Flat on_remove diff counting (oa/schedule style participantUserIds on before_record)
            from types import SimpleNamespace
            sched_spec = SimpleNamespace(resolve_field=lambda k: SimpleNamespace(name=k, readback_projection=()))
            self.assertEqual(
                port.count_companion_rows(
                    sched_spec,
                    30,
                    {"participantUserIds": [101]},
                    before_record={"id": 30, "participantUserIds": [101, 102, 103]},
                    side_effect={"trigger_mode": "on_remove", "trigger_fields": ["participantUserIds"]},
                ),
                2,
            )

            # w0-12 + W0 §6 Item 9: derived_display_fields on keeperUserId + negated boolean encoding
            seal_spec = updates["demo/seal"]
            self.assertEqual(seal_spec.resolve_field("keeperUserId").derived_display_fields, ("keeperName",))
            seal_handler = ConventionUpdateHandler(port)
            mut_seal = seal_handler.prepare(
                {"entity": "demo/seal", "target": "公章1（ID=20）", "changes": [{"field": "keeperUserId", "value": "李四（ID=6）"}, {"field": "frozen", "value": "不冻结"}]},
                context=_ctx(),
            )
            self.assertEqual(mut_seal.args["payload"]["frozen"], False)
            seal_prop = BusinessMutationProposal(
                tool="update_record",
                args=mut_seal.args,
                effect=mut_seal.effect,
                targets=mut_seal.targets,
                nonce="f" * 32,
                details=mut_seal.details,
                effect_projection=mut_seal.effect_projection,
            )
            seal_handler.validate_provenance(
                mut_seal.args,
                ("把公章改为不冻结，保管人换成 李四（ID=6）",),
                seal_prop,
            )
            res_seal = seal_handler.dispatch(mut_seal.args, context=_ctx())
            self.assertTrue(res_seal.content["verified"])
            self.assertEqual(client.seal["keeperName"], "李四")

    def test_s1_ids_derived_display_scoped_recheck_and_page_fallback(self):
        from web_operation_agent.business.convention_writes import ConventionUpdateHandler
        from web_operation_agent.business.errors import BusinessMutationIndeterminate
        from web_operation_agent_yudao.reads.client import YudaoReadRefused

        with tempfile.TemporaryDirectory() as tmp:
            troot = Path(tmp)
            _write_synthetic_release(troot)
            mod = troot / "server/yudao-module-demo/src/main/java/cn/iocoder/yudao/module/demo"
            for sub in ("controller/admin/sched", "service/sched"):
                (mod / sub).mkdir(parents=True, exist_ok=True)
            (mod / "controller/admin/sched/DemoSchedController.java").write_text(
                "@RequestMapping(\"/demo/sched\")\npublic class DemoSchedController {\n"
                "  private DemoSchedService schedService;\n"
                "  @PutMapping(\"/update\") public CommonResult<Boolean> updateSched(@RequestBody DemoSchedReqVO reqVO) { schedService.updateSched(reqVO); return success(true); }\n"
                "  @GetMapping(\"/get\") public CommonResult<DemoSchedRespVO> getSched(@RequestParam(\"id\") Long id) { return null; }\n"
                "}\n",
                encoding="utf-8",
            )
            (mod / "service/sched/DemoSchedServiceImpl.java").write_text(
                "public class DemoSchedServiceImpl implements DemoSchedService {\n"
                "  private DemoSchedMapper schedMapper;\n"
                "  private DemoSchedLineMapper lineMapper;\n"
                "  public void updateSched(DemoSchedReqVO reqVO) {\n"
                "    schedMapper.updateById(BeanUtils.toBean(reqVO, DemoSchedDO.class));\n"
                "    lineMapper.insertBatch(null);\n"
                "  }\n"
                "}\n",
                encoding="utf-8",
            )

            class IdsClient(FakeYudaoClient):
                tenant = "1"

                def __init__(self):
                    super().__init__()
                    self.sched = {
                        "id": 30,
                        "title": "周会",
                        "description": "原日程",
                        "participantUserIds": [5],
                        "participantUserNames": ["张三"],
                        "participants": [{"userId": 5, "userName": "张三"}],
                    }
                    self.drift_on_desc = False
                    self.ctr_page_rows = [{"id": 701, "name": "合同701", "customerId": 10}]
                    self.calls: list[str] = []

                def get(self, path: str, **params):
                    self.calls.append(path)
                    if path == "demo/sched/get":
                        return {k: (list(v) if isinstance(v, list) else v) for k, v in self.sched.items()}
                    if path == "demo/sched/page":
                        return {"list": [dict(self.sched)]}
                    if path == "system/user/simple-list":
                        return [{"id": 5, "nickname": "张三"}, {"id": 6, "nickname": "李四"}]
                    if path == "mes/wm/stocktaking-task/page":
                        return {"list": [{"id": 44, "name": "盘点44"}]}
                    if path == "mes/wm/stocktaking-task-line/simple-list":
                        if "taskId" not in params:
                            raise YudaoReadRefused("taskId不能为空", code=400)
                        return [{"id": 501, "itemName": "铝材"}] if params["taskId"] == 44 else []
                    if path == "demo/ctr/simple-list":
                        if "customerId" not in params:
                            raise YudaoReadRefused("customerId不能为空", code=400)
                        return [{"id": 702, "name": "合同702", "customerId": 11}] if params["customerId"] == 11 else []
                    if path == "demo/ctr/page":
                        return {"list": list(self.ctr_page_rows)}
                    if path == "demo/customer/simple-list":
                        return [{"id": 11, "name": "客户11"}]
                    return super().get(path, **params)

                def write_once(self, method: str, path: str, *, body=None, **_kw):
                    if path == "demo/sched/update":
                        b = dict(body or {})
                        self.sched["description"] = b.get("description", self.sched["description"])
                        if self.drift_on_desc:
                            self.sched["participants"] = [{"userId": 99, "userName": "漂移"}]
                        if b.get("participantUserIds") != self.sched["participantUserIds"]:
                            uids = list(b.get("participantUserIds") or [])
                            self.sched["participantUserIds"] = uids
                            names = {5: "张三", 6: "李四"}
                            self.sched["participantUserNames"] = [names[u] for u in uids]
                            self.sched["participants"] = [{"userId": u, "userName": names[u]} for u in uids]
                        return True
                    return super().write_once(method, path, body=body)

            docs = {
                "paths": {
                    "/admin-api/demo/sched/update": {"put": {"requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/SchedReq"}}}}, "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultBoolean"}}}}}}},
                    "/admin-api/demo/sched/get": {"get": {"parameters": [{"name": "id", "in": "query", "required": True}], "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/SchedResp"}}}}}}},
                    "/admin-api/demo/sched/page": {"get": {"parameters": [], "responses": {"200": {"content": {"*/*": {"schema": {"type": "object"}}}}}}},
                    "/admin-api/system/user/simple-list": {"get": {"parameters": [], "responses": {"200": {"content": {"*/*": {"schema": {"type": "array"}}}}}}},
                    "/admin-api/mes/wm/stocktaking-task/page": {"get": {"parameters": [], "responses": {"200": {"content": {"*/*": {"schema": {"type": "object"}}}}}}},
                    "/admin-api/mes/wm/stocktaking-task-line/simple-list": {"get": {"parameters": [{"name": "taskId", "in": "query", "required": True, "schema": {"type": "integer"}}], "responses": {"200": {"content": {"*/*": {"schema": {"type": "array"}}}}}}},
                    "/admin-api/demo/customer/simple-list": {"get": {"parameters": [], "responses": {"200": {"content": {"*/*": {"schema": {"type": "array"}}}}}}},
                    "/admin-api/demo/ctr/simple-list": {"get": {"parameters": [{"name": "customerId", "in": "query", "required": True, "schema": {"type": "integer"}}], "responses": {"200": {"content": {"*/*": {"schema": {"type": "array"}}}}}}},
                    "/admin-api/demo/ctr/page": {"get": {"parameters": [{"name": "pageNo", "in": "query", "required": True}, {"name": "pageSize", "in": "query", "required": True}], "responses": {"200": {"content": {"*/*": {"schema": {"type": "object"}}}}}}},
                },
                "components": {
                    "schemas": {
                        "CommonResultBoolean": {"type": "object"},
                        "SchedParticipant": {"type": "object", "properties": {"userId": {"type": "integer"}, "userName": {"type": "string"}}},
                        "SchedReq": {"type": "object", "required": ["id"], "properties": {"id": {"type": "integer"}, "title": {"type": "string"}, "description": {"type": "string"}, "participantUserIds": {"type": "array", "items": {"type": "integer"}}}},
                        "SchedResp": {
                            "type": "object",
                            "properties": {
                                "data": {
                                    "type": "object",
                                    "properties": {
                                        "id": {"type": "integer"},
                                        "title": {"type": "string"},
                                        "description": {"type": "string"},
                                        "participantUserIds": {"type": "array", "items": {"type": "integer"}},
                                        "participantUserNames": {"type": "array", "items": {"type": "string"}},
                                        "participants": {"type": "array", "items": {"$ref": "#/components/schemas/SchedParticipant"}},
                                    },
                                }
                            },
                        },
                    }
                },
            }

            client = IdsClient()
            port = YudaoConventionWritePort(client, FakeGoalData(docs, source=YudaoSource(troot, release="v-s1-ids")))
            sched_spec = port.update_specs()["demo/sched"]
            self.assertEqual(
                sched_spec.resolve_field("participantUserIds").derived_display_fields,
                ("participantUserNames", "participants"),
            )

            handler = ConventionUpdateHandler(port)
            # Updating participantUserIds allows derived participantUserNames + participants changes
            mut_ids = handler.prepare(
                {"entity": "demo/sched", "target": "周会（ID=30）", "changes": [{"field": "participantUserIds", "value": ["张三（ID=5）", "李四（ID=6）"]}]},
                context=_ctx(),
            )
            res_ids = handler.dispatch(mut_ids.args, context=_ctx())
            self.assertTrue(res_ids.content["verified"])

            # Updating description still catches unexpected drift in participants
            client.drift_on_desc = True
            mut_desc = handler.prepare(
                {"entity": "demo/sched", "target": "周会（ID=30）", "changes": [{"field": "description", "value": "改描述"}]},
                context=_ctx(),
            )
            with self.assertRaises(BusinessMutationIndeterminate):
                handler.dispatch(mut_desc.args, context=_ctx())

            # Required taskId in simple-list is carried into binding query_params for recheck_bindings
            line_id, _, line_bind = port._resolve_single_ref("mes/wm/stocktaking-task-line", "铝材（ID=501）")
            self.assertEqual(line_id, 501)
            self.assertEqual(line_bind["query_params"].get("taskId"), 44)
            port.recheck_bindings([line_bind], actor_id="1")

            # Scoped simple-list prefers /page before scanning parents, and falls back when /page is empty
            lp1, _, rows1, qp1 = port._list_ref_rows("demo/ctr")
            self.assertEqual(lp1, "demo/ctr/page")
            self.assertEqual([r["id"] for r in rows1], [701])
            self.assertNotIn("demo/customer/simple-list", client.calls)

            client.ctr_page_rows = []
            lp2, _, rows2, qp2 = port._list_ref_rows("demo/ctr")
            self.assertEqual(lp2, "demo/ctr/simple-list")
            self.assertEqual([r["id"] for r in rows2], [702])
            self.assertEqual(qp2, {})

    def test_s1_f2_precision_helper_forwarding_tiers_required_empty_defaults_and_child_ctx(self):
        from web_operation_agent_yudao.rules.compiled_write_source import CompiledFieldDefault, _infer_f2_reference
        from web_operation_agent_yudao.rules.ui_source import UiSource

        with tempfile.TemporaryDirectory() as tmp:
            troot = Path(tmp)
            _write_synthetic_release(troot)
            mod = troot / "server/yudao-module-demo/src/main/java/cn/iocoder/yudao/module/demo"
            for sub in ("controller/admin/iqc", "controller/admin/ws", "controller/admin/rec", "service/iqc", "service/ws", "service/rec"):
                (mod / sub).mkdir(parents=True, exist_ok=True)
            ui_view = troot / "ui/src/views/demo/rec"
            ui_view.mkdir(parents=True, exist_ok=True)
            (troot / "ui/src/router/modules").mkdir(parents=True, exist_ok=True)
            (troot / "ui/src/router/modules/remaining.ts").write_text("export default []\n", encoding="utf-8")
            (troot / "ui/src/api/demo").mkdir(parents=True, exist_ok=True)
            (troot / "ui/src/api/demo/rec.ts").write_text(
                "export const createRec = (data: any) => {\n"
                "  return request.post({ url: '/demo/rec/create', data })\n"
                "}\n",
                encoding="utf-8",
            )
            (ui_view / "RecForm.vue").write_text(
                "<template><el-form :model='formData'></el-form></template>\n"
                "<script setup lang='ts'>\n"
                "import * as RecApi from '@/api/demo/rec'\n"
                "const formData = ref({ optTags: [], reqTags: [], name: '' })\n"
                "const resetForm = () => { formData.value = { optTags: [], reqTags: [], name: '' } }\n"
                "const submitForm = async () => { await RecApi.createRec(formData.value) }\n"
                "</script>\n",
                encoding="utf-8",
            )

            # IQC: single-arg itemService.validateItemExists(reqVO.getItemId()) vs multi-arg child lookup
            (mod / "controller/admin/iqc/DemoIqcController.java").write_text(
                "@RequestMapping(\"/demo/iqc\")\npublic class DemoIqcController {\n"
                "  private DemoIqcService iqcService;\n"
                "  @PostMapping(\"/create\") public CommonResult<Long> createIqc(@RequestBody IqcReqVO reqVO) { return success(iqcService.createIqc(reqVO)); }\n"
                "  @GetMapping(\"/get\") public CommonResult<IqcRespVO> getIqc(@RequestParam(\"id\") Long id) { return null; }\n"
                "}\n",
                encoding="utf-8",
            )
            (mod / "service/iqc/DemoIqcServiceImpl.java").write_text(
                "public class DemoIqcServiceImpl implements DemoIqcService {\n"
                "  private DemoIqcMapper iqcMapper;\n"
                "  private DemoMdItemService itemService;\n"
                "  private DemoTplItemService tplItemService;\n"
                "  public Long createIqc(IqcReqVO reqVO) {\n"
                "    itemService.validateItemExists(reqVO.getItemId());\n"
                "    tplItemService.getRequiredTemplateByItemIdAndType(reqVO.getItemId(), 1);\n"
                "    iqcMapper.insert(BeanUtils.toBean(reqVO, DemoIqcDO.class));\n"
                "    return 1L;\n"
                "  }\n"
                "}\n",
                encoding="utf-8",
            )

            # WS: 1-hop private helper forwarding validateWorkshopExists(reqVO.getWorkshopId()) -> workshopService.getWorkshop(workshopId)
            (mod / "controller/admin/ws/DemoWsController.java").write_text(
                "@RequestMapping(\"/demo/ws\")\npublic class DemoWsController {\n"
                "  private DemoWsService wsService;\n"
                "  @PostMapping(\"/create\") public CommonResult<Long> createWs(@RequestBody WsReqVO reqVO) { return success(wsService.createWs(reqVO)); }\n"
                "  @GetMapping(\"/get\") public CommonResult<WsRespVO> getWs(@RequestParam(\"id\") Long id) { return null; }\n"
                "}\n",
                encoding="utf-8",
            )
            (mod / "service/ws/DemoWsServiceImpl.java").write_text(
                "public class DemoWsServiceImpl implements DemoWsService {\n"
                "  private DemoWsMapper wsMapper;\n"
                "  private DemoMdWorkshopService workshopService;\n"
                "  public Long createWs(WsReqVO reqVO) {\n"
                "    validateWsSave(reqVO);\n"
                "    wsMapper.insert(BeanUtils.toBean(reqVO, DemoWsDO.class));\n"
                "    return 1L;\n"
                "  }\n"
                "  private void validateWsSave(WsReqVO reqVO) { validateWorkshopExists(reqVO.getWorkshopId()); }\n"
                "  private void validateWorkshopExists(Long workshopId) { workshopService.getWorkshop(workshopId); }\n"
                "}\n",
                encoding="utf-8",
            )

            # REC: required @NotEmpty [] default stripped while optional [] preserved; child collection gets f2_ctx
            (mod / "controller/admin/rec/vo").mkdir(parents=True, exist_ok=True)
            (mod / "controller/admin/rec/vo/RecReqVO.java").write_text(
                "public class RecReqVO {\n"
                "  @NotBlank private String name;\n"
                "  @NotEmpty private List<Integer> reqTags;\n"
                "  private List<Integer> optTags;\n"
                "  private List<RecItem> items;\n"
                "}\n",
                encoding="utf-8",
            )
            (mod / "controller/admin/rec/DemoRecController.java").write_text(
                "@RequestMapping(\"/demo/rec\")\npublic class DemoRecController {\n"
                "  private DemoRecService recService;\n"
                "  @PostMapping(\"/create\") public CommonResult<Long> createRec(@RequestBody RecReqVO reqVO) { return success(recService.createRec(reqVO)); }\n"
                "  @GetMapping(\"/get\") public CommonResult<RecRespVO> getRec(@RequestParam(\"id\") Long id) { return null; }\n"
                "}\n",
                encoding="utf-8",
            )
            (mod / "service/rec/DemoRecServiceImpl.java").write_text(
                "public class DemoRecServiceImpl implements DemoRecService {\n"
                "  private DemoRecMapper recMapper;\n"
                "  private DemoRecLineMapper recLineMapper;\n"
                "  public Long createRec(RecReqVO reqVO) {\n"
                "    recMapper.insert(BeanUtils.toBean(reqVO, DemoRecDO.class));\n"
                "    recLineMapper.insertBatch(null);\n"
                "    return 1L;\n"
                "  }\n"
                "}\n",
                encoding="utf-8",
            )

            src = YudaoSource(troot, release="v-s1-f2p")
            ui = UiSource.read(troot / "ui")
            docs = {
                "paths": {
                    "/admin-api/demo/iqc/create": {"post": {"requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/IqcReqVO"}}}}, "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultLong"}}}}}}},
                    "/admin-api/demo/iqc/get": {"get": {"parameters": [{"name": "id", "in": "query", "required": True}], "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/IqcRespVO"}}}}}}},
                    "/admin-api/demo/ws/create": {"post": {"requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/WsReqVO"}}}}, "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultLong"}}}}}}},
                    "/admin-api/demo/ws/get": {"get": {"parameters": [{"name": "id", "in": "query", "required": True}], "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/WsRespVO"}}}}}}},
                    "/admin-api/demo/rec/create": {"post": {"requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/RecReqVO"}}}}, "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultLong"}}}}}}},
                    "/admin-api/demo/rec/get": {"get": {"parameters": [{"name": "id", "in": "query", "required": True}], "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/RecRespVO"}}}}}}},
                    "/admin-api/demo/md/item/page": {"get": {"parameters": [], "responses": {"200": {"content": {"*/*": {"schema": {"type": "object"}}}}}}},
                    "/admin-api/demo/md-workshop/page": {"get": {"parameters": [], "responses": {"200": {"content": {"*/*": {"schema": {"type": "object"}}}}}}},
                    "/admin-api/demo/wm/warehouse-area/page": {"get": {"parameters": [], "responses": {"200": {"content": {"*/*": {"schema": {"type": "object"}}}}}}},
                    "/admin-api/demo/wm/stocktaking-task/page": {"get": {"parameters": [], "responses": {"200": {"content": {"*/*": {"schema": {"type": "object"}}}}}}},
                },
                "components": {
                    "schemas": {
                        "CommonResultLong": {"type": "object"},
                        "IqcReqVO": {"type": "object", "required": ["itemId"], "properties": {"itemId": {"type": "integer"}}},
                        "IqcRespVO": {"type": "object", "properties": {"data": {"type": "object", "properties": {"id": {"type": "integer"}, "itemId": {"type": "integer"}}}}},
                        "WsReqVO": {"type": "object", "required": ["workshopId", "fromAreaId"], "properties": {"workshopId": {"type": "integer"}, "fromAreaId": {"type": "integer"}}},
                        "WsRespVO": {"type": "object", "properties": {"data": {"type": "object", "properties": {"id": {"type": "integer"}, "workshopId": {"type": "integer"}, "fromAreaId": {"type": "integer"}}}}},
                        "RecItem": {"type": "object", "required": ["itemId"], "properties": {"itemId": {"type": "integer"}}},
                        "RecReqVO": {"type": "object", "required": ["name", "reqTags"], "properties": {"name": {"type": "string"}, "reqTags": {"type": "array", "items": {"type": "integer"}}, "optTags": {"type": "array", "items": {"type": "integer"}}, "items": {"type": "array", "items": {"$ref": "#/components/schemas/RecItem"}}}},
                        "RecRespVO": {"type": "object", "properties": {"data": {"type": "object", "properties": {"id": {"type": "integer"}, "name": {"type": "string"}, "reqTags": {"type": "array", "items": {"type": "integer"}}, "optTags": {"type": "array", "items": {"type": "integer"}}, "items": {"type": "array", "items": {"$ref": "#/components/schemas/RecItem"}}}}}},
                    }
                },
            }
            gd = FakeGoalData(docs, source=src)
            gd._ui = ui
            port = YudaoConventionWritePort(FakeYudaoClient(), gd)
            creates = port.create_specs()

            # Single-arg Source A + 1-hop helper forwarding + directional Tier 4 + child collection f2_ctx
            self.assertEqual(creates["demo/iqc"].resolve_field("itemId").reference_entity, "demo/md/item")
            self.assertEqual(creates["demo/ws"].resolve_field("workshopId").reference_entity, "demo/md-workshop")
            self.assertEqual(creates["demo/ws"].resolve_field("fromAreaId").reference_entity, "demo/wm/warehouse-area")
            self.assertEqual(creates["demo/rec"].collections[0].resolve_field("itemId").reference_entity, "demo/md/item")

            # Parent-prefix Tier 2 match
            self.assertEqual(
                _infer_f2_reference(
                    "demo/wm/stocktaking-task-result", "taskId", "integer", None,
                    source=src, svc_by_iface={}, parsed_svc_cache={},
                    listable_entities={"demo/wm/stocktaking-task", "demo/pro/task"},
                    unique_svc_entity={}, ui_field_refs={},
                ),
                "demo/wm/stocktaking-task",
            )

            # Empty array literal default rejected for required field, preserved for optional field
            rec_defs = {d.field: d for d in creates["demo/rec"].defaults}
            self.assertNotIn("reqTags", rec_defs)
            self.assertEqual(rec_defs["optTags"], CompiledFieldDefault("optTags", "literal", [], "[]（空列表）"))

    def test_s1_step2_qualified_f2_validate2_polymorphic_and_tier25_subprefix(self):
        from web_operation_agent_yudao.rules.compiled_write_source import _infer_f2_reference

        with tempfile.TemporaryDirectory() as tmp:
            troot = Path(tmp)
            (troot / "java/demo").mkdir(parents=True)

            (troot / "java/demo/DemoMdVendorServiceImpl.java").write_text(
                "public class DemoMdVendorServiceImpl implements DemoMdVendorService {}\n", encoding="utf-8"
            )
            (troot / "java/demo/DemoMdVendorController.java").write_text(
                '@RequestMapping("/demo/md-vendor")\npublic class DemoMdVendorController { private DemoMdVendorService s; }\n',
                encoding="utf-8",
            )
            (troot / "java/demo/DemoDvCheckPlanServiceImpl.java").write_text(
                "public class DemoDvCheckPlanServiceImpl implements DemoDvCheckPlanService {}\n", encoding="utf-8"
            )
            (troot / "java/demo/DemoDvCheckPlanController.java").write_text(
                '@RequestMapping("/demo/dv/check-plan")\npublic class DemoDvCheckPlanController { private DemoDvCheckPlanService s; }\n',
                encoding="utf-8",
            )
            (troot / "java/demo/DemoCalPlanServiceImpl.java").write_text(
                "public class DemoCalPlanServiceImpl implements DemoCalPlanService {}\n", encoding="utf-8"
            )
            (troot / "java/demo/DemoCalPlanController.java").write_text(
                '@RequestMapping("/demo/cal/plan")\npublic class DemoCalPlanController { private DemoCalPlanService s; }\n',
                encoding="utf-8",
            )
            (troot / "java/demo/DemoArrivalServiceImpl.java").write_text(
                """
                public class DemoArrivalServiceImpl implements DemoArrivalService {
                    private cn.iocoder.demo.DemoMdVendorService vendorService;
                    public Long createArrival(ArrivalReqVO reqVO) {
                        vendorService.validateVendorExists(reqVO.getVendorId());
                        return 1L;
                    }
                }
                """,
                encoding="utf-8",
            )
            (troot / "java/demo/DemoArrivalController.java").write_text(
                """
                @RequestMapping("/demo/wm/arrival-notice")
                public class DemoArrivalController {
                    private DemoArrivalService arrivalService;
                    @PostMapping("/create")
                    public CommonResult<Long> create(@RequestBody ArrivalReqVO reqVO) {
                        return success(arrivalService.createArrival(reqVO));
                    }
                }
                """,
                encoding="utf-8",
            )
            (troot / "java/demo/DemoDvCheckRecordServiceImpl.java").write_text(
                """
                public class DemoDvCheckRecordServiceImpl implements DemoDvCheckRecordService {
                    private DemoDvCheckPlanService checkPlanService;
                    public Long createCheckRecord(CheckRecordReqVO reqVO) {
                        checkPlanService.validateCheckPlanExistsAndType(reqVO.getPlanId(), 1);
                        return 1L;
                    }
                }
                """,
                encoding="utf-8",
            )
            (troot / "java/demo/DemoDvCheckRecordController.java").write_text(
                """
                @RequestMapping("/demo/dv/check-record")
                public class DemoDvCheckRecordController {
                    private DemoDvCheckRecordService checkRecordService;
                    @PostMapping("/create")
                    public CommonResult<Long> create(@RequestBody CheckRecordReqVO reqVO) {
                        return success(checkRecordService.createCheckRecord(reqVO));
                    }
                }
                """,
                encoding="utf-8",
            )
            (troot / "java/demo/DemoQcOqcServiceImpl.java").write_text(
                "public class DemoQcOqcServiceImpl implements DemoQcOqcService { public Long createOqc(OqcReqVO reqVO) { return 1L; } }\n",
                encoding="utf-8",
            )
            (troot / "java/demo/DemoQcOqcController.java").write_text(
                """
                @RequestMapping("/demo/qc/oqc")
                public class DemoQcOqcController {
                    private DemoQcOqcService oqcService;
                    @PostMapping("/create")
                    public CommonResult<Long> create(@RequestBody OqcReqVO reqVO) {
                        return success(oqcService.createOqc(reqVO));
                    }
                }
                """,
                encoding="utf-8",
            )

            src = YudaoSource(troot, release="v-s1-step2-fixes")
            docs = {
                "paths": {
                    "/admin-api/demo/md-vendor/page": {"get": {"parameters": [], "responses": {"200": {"content": {"*/*": {"schema": {"type": "object"}}}}}}},
                    "/admin-api/demo/dv/check-plan/page": {"get": {"parameters": [], "responses": {"200": {"content": {"*/*": {"schema": {"type": "object"}}}}}}},
                    "/admin-api/demo/cal/plan/page": {"get": {"parameters": [], "responses": {"200": {"content": {"*/*": {"schema": {"type": "object"}}}}}}},
                    "/admin-api/demo/wm/product-sales-line/page": {"get": {"parameters": [], "responses": {"200": {"content": {"*/*": {"schema": {"type": "object"}}}}}}},
                    "/admin-api/demo/wm/arrival-notice/create": {"post": {"requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/ArrivalReqVO"}}}}, "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultLong"}}}}}}},
                    "/admin-api/demo/wm/arrival-notice/get": {"get": {"parameters": [{"name": "id", "in": "query", "required": True}], "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/ArrivalRespVO"}}}}}}},
                    "/admin-api/demo/dv/check-record/create": {"post": {"requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/CheckRecordReqVO"}}}}, "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultLong"}}}}}}},
                    "/admin-api/demo/dv/check-record/get": {"get": {"parameters": [{"name": "id", "in": "query", "required": True}], "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CheckRecordRespVO"}}}}}}},
                    "/admin-api/demo/qc/oqc/create": {"post": {"requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/OqcReqVO"}}}}, "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultLong"}}}}}}},
                    "/admin-api/demo/qc/oqc/get": {"get": {"parameters": [{"name": "id", "in": "query", "required": True}], "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/OqcRespVO"}}}}}}},
                },
                "components": {
                    "schemas": {
                        "CommonResultLong": {"type": "object"},
                        "ArrivalReqVO": {"type": "object", "required": ["vendorId"], "properties": {"vendorId": {"type": "integer"}}},
                        "ArrivalRespVO": {"type": "object", "properties": {"data": {"type": "object", "properties": {"id": {"type": "integer"}, "vendorId": {"type": "integer"}}}}},
                        "CheckRecordReqVO": {"type": "object", "properties": {"planId": {"type": "integer"}}},
                        "CheckRecordRespVO": {"type": "object", "properties": {"data": {"type": "object", "properties": {"id": {"type": "integer"}, "planId": {"type": "integer"}}}}},
                        "OqcReqVO": {"type": "object", "properties": {"sourceDocId": {"type": "integer"}, "sourceLineId": {"type": "integer"}}},
                        "OqcRespVO": {"type": "object", "properties": {"data": {"type": "object", "properties": {"id": {"type": "integer"}, "sourceDocId": {"type": "integer"}, "sourceLineId": {"type": "integer"}}}}},
                    }
                },
            }
            gd = FakeGoalData(docs, source=src)
            gd._ui = None
            port = YudaoConventionWritePort(FakeYudaoClient(), gd)
            creates = port.create_specs()

            self.assertEqual(creates["demo/wm/arrival-notice"].resolve_field("vendorId").reference_entity, "demo/md-vendor")
            self.assertEqual(creates["demo/dv/check-record"].resolve_field("planId").reference_entity, "demo/dv/check-plan")
            self.assertEqual(creates["demo/qc/oqc"].resolve_field("sourceDocId").reference_entity, "")
            self.assertEqual(creates["demo/qc/oqc"].resolve_field("sourceLineId").reference_entity, "")

            # Pure Tier 2.5 submodule suffix preference without Source A
            self.assertEqual(
                _infer_f2_reference(
                    "demo/dv/check-record", "planId", "integer", None,
                    source=src, svc_by_iface={}, parsed_svc_cache={},
                    listable_entities={"demo/dv/check-plan", "demo/cal/plan"},
                    unique_svc_entity={}, ui_field_refs={},
                ),
                "demo/dv/check-plan",
            )

            from web_operation_agent_yudao.rules.compiled_write_source import _infer_extended_reference
            self.assertEqual(
                _infer_extended_reference("oa/travel-apply", "departureAreaId", "integer", "出发地区编号", set()),
                "system/area",
            )
            self.assertEqual(
                _infer_extended_reference("mes/wm/transfer-line", "fromAreaId", "integer", "移出库位编号", set()),
                "",
            )

    def test_s1_step2_boolean_dict_emp_page_paginated_recheck_and_scoped_relation(self):
        from web_operation_agent.business.compiled_writes import (
            CompiledRelationHandler,
            CompiledRelationSpec,
        )
        from web_operation_agent.business.convention_writes import ConventionFieldSpec, ConventionUpdateSpec

        class Step2Client(FakeYudaoClient):
            def __init__(self):
                super().__init__()
                self.records[("demo/item", 1)] = {"id": 1, "name": "物料1"}
                self.records[("demo/item", 105)] = {"id": 105, "name": "物料105"}
                self.records[("pms/pm/work-item", 20)] = {"id": 20, "name": "工作项A", "projectId": 10, "type": 2, "statusId": 301}
                self.status_list_calls: list[dict] = []
                self.wi_status_rows = {
                    (10, 2): [{"id": 301, "name": "待处理"}, {"id": 302, "name": "已完成"}],
                }
                self.item_get_name = "物料105"

            def get(self, path: str, **params):
                if path == "system/dict-data/simple-list":
                    return [
                        {"dictType": "infra_boolean_string", "label": "是", "value": "true"},
                        {"dictType": "infra_boolean_string", "label": "否", "value": "false"},
                    ]
                if path == "demo/item/page":
                    return {"total": 2, "list": [{"id": 1, "name": "物料1"}]}
                if path == "demo/item/get":
                    if int(params["id"]) == 105:
                        return {"id": 105, "name": self.item_get_name}
                    return None
                if path == "pms/pm/work-item/get":
                    return copy.deepcopy(self.records.get(("pms/pm/work-item", int(params["id"]))))
                if path == "pms/pm/work-item-status/list":
                    self.status_list_calls.append(dict(params))
                    return list(self.wi_status_rows.get((int(params["projectId"]), int(params["type"])), []))
                return super().get(path, **params)

        docs = {
            "paths": {
                "/admin-api/hrm/employee/simple-list": {"get": {"parameters": [{"name": "ids", "in": "query", "required": True}], "responses": {"200": {"description": "ok"}}}},
                "/admin-api/hrm/employee/page": {"get": {"parameters": [], "responses": {"200": {"description": "ok"}}}},
                "/admin-api/demo/emp/simple-list": {"get": {"parameters": [{"name": "ids", "in": "query", "required": True}], "responses": {"200": {"description": "ok"}}}},
                "/admin-api/demo/emp/page": {"get": {"parameters": [], "responses": {"200": {"description": "ok"}}}},
                "/admin-api/demo/item/page": {"get": {"parameters": [], "responses": {"200": {"description": "ok"}}}},
                "/admin-api/demo/item/get": {"get": {"parameters": [{"name": "id", "in": "query", "required": True}], "responses": {"200": {"description": "ok"}}}},
                "/admin-api/pms/pm/work-item-status/list": {
                    "get": {
                        "parameters": [
                            {"name": "projectId", "in": "query", "required": True},
                            {"name": "type", "in": "query", "required": True},
                        ],
                        "responses": {"200": {"description": "ok"}},
                    }
                },
            },
            "components": {"schemas": {}},
        }
        client = Step2Client()
        port = YudaoConventionWritePort(client, FakeGoalData(docs))

        # 1. infra_boolean_string dict boolean roundtrip
        bool_field = ConventionFieldSpec(
            name="padded",
            kind="boolean",
            label="是否补齐",
            required=True,
            enum_type="infra_boolean_string",
        )
        dummy_spec = ConventionUpdateSpec(entity="demo/rule", label="编码规则", fields=(bool_field,))
        api_v, old_disp, new_disp, b_dict = port.encode_field(dummy_spec, bool_field, True, {"padded": False})
        self.assertIs(api_v, True)
        self.assertEqual(old_disp, "否")
        self.assertEqual(new_disp, "是")
        self.assertEqual(b_dict["code"], "true")
        port.recheck_bindings([b_dict], actor_id="9")
        self.assertTrue(port.matches_readback_value(dummy_spec, bool_field, True, api_v))

        api_v2, _, new_disp2, _ = port.encode_field(dummy_spec, bool_field, "否", {})
        self.assertIs(api_v2, False)
        self.assertEqual(new_disp2, "否")

        # 2. _ref_endpoint_for skips simple-list requiring `ids` and picks /page
        self.assertEqual(port._ref_endpoint_for("hrm/employee")[0], "hrm/employee/page")
        self.assertEqual(port._ref_endpoint_for("demo/emp")[0], "demo/emp/page")

        # 3. Paginated /page ref past page 1 falls back to /get in _resolve_single_ref & recheck_bindings
        item_field = ConventionFieldSpec(name="itemId", kind="integer", label="物料", required=True, reference_entity="demo/item")
        rid, rlabel, r_bind = port._resolve_single_ref("demo/item", "物料105（ID=105）")
        self.assertEqual(rid, 105)
        self.assertEqual(rlabel, "物料105")
        self.assertEqual(r_bind.get("read_entity"), "demo/item")
        port.recheck_bindings([r_bind], actor_id="9")
        client.item_get_name = "被改名物料"
        with self.assertRaises(BusinessMutationRefusedError):
            port.recheck_bindings([r_bind], actor_id="9")

        # 4. CompiledRelationHandler.prepare forwards required target record query params (projectId, type)
        rel_spec = CompiledRelationSpec(
            entity="pms/pm/work-item",
            label="工作项",
            relation="status",
            relation_label="工作项状态",
            target_entity="pms/pm/work-item-status",
            action_path="pms/pm/work-item/update-status",
            read_path="pms/pm/work-item/get",
            target_param="id",
            items_param="statusId",
            http_method="PUT",
            single_value=True,
        )
        # Monkeypatch relation_specs & read_relation_ids locally for unit verification
        port.relation_specs = lambda: {"pms/pm/work-item": (rel_spec,)}
        port.read_relation_ids = lambda sp, tid: [301]
        handler = CompiledRelationHandler(port)
        prep = handler.prepare(
            {"entity": "pms/pm/work-item", "target": "工作项A（ID=20）", "relation": "status", "items": ["已完成"]},
            context=_ctx(),
        )
        self.assertEqual(prep.args["after_ids"], [302])
        self.assertTrue(any(c == {"projectId": 10, "type": 2} for c in client.status_list_calls))

        # 5. ISO-8601 'T' separator, missing seconds, .000, and midnight date normalization
        ts_field = ConventionFieldSpec(name="startTime", kind="integer", label="开始时间", date_kind="epoch_ms")
        dt_field = ConventionFieldSpec(name="planDate", kind="string", label="计划日期", date_kind="date")
        date_spec = ConventionUpdateSpec(entity="demo/rule", label="编码规则", fields=(ts_field, dt_field))
        for variant in ("2026-10-25T14:30:00", "2026-10-25T14:30", "2026-10-25 14:30", "2026-10-25 14:30:00.000"):
            ms_val, _, disp_val, _ = port.encode_field(date_spec, ts_field, variant, {})
            self.assertEqual(disp_val, "2026-10-25 14:30:00")
            self.assertIsInstance(ms_val, int)
        for d_variant in ("2026-10-25", "2026-10-25 00:00:00", "2026-10-25T00:00"):
            d_val, _, d_disp, _ = port.encode_field(date_spec, dt_field, d_variant, {})
            self.assertEqual((d_val, d_disp), ("2026-10-25", "2026-10-25"))
        with self.assertRaises(BusinessToolRequestError):
            port.encode_field(date_spec, dt_field, "2026-10-25T14:30:00", {})
        from web_operation_agent.business.convention_writes import ValidationRuleSpec, evaluate_validation_rules
        order_rule = (ValidationRuleSpec(kind="date_order", fields=("s", "e"), message="起止顺序错误"),)
        self.assertEqual(evaluate_validation_rules(order_rule, {"s": "2026-10-25T09:00", "e": "2026-10-25 18:00:00"}), [])
        self.assertEqual(len(evaluate_validation_rules(order_rule, {"s": "2026-10-25T19:00", "e": "2026-10-25 18:00:00"})), 1)


if __name__ == "__main__":
    unittest.main()
