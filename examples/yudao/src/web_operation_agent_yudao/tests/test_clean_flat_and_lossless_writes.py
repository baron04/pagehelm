"""Regression and contract unit tests for P56-T14 Wave 1 (D1, D3, D4, D6, D7, D9)."""
from __future__ import annotations

from pathlib import Path
import tempfile
import time
import unittest
from types import SimpleNamespace

from web_operation_agent.business.errors import BusinessMutationIndeterminate, BusinessToolRequestError
from web_operation_agent.execution.draft_handoff import field_identity, handoff_draft
from web_operation_agent.schemas.browser import ElementRef, PageObservation
from web_operation_agent.state.identity import OperationContext, PrincipalContext
from web_operation_agent_yudao.executor.actor_knowledge import ActorKnowledge
from web_operation_agent_yudao.executor.page_module_context import resolve_prompt_module_clues
from web_operation_agent_yudao.executor.slim_loop import YudaoLoopProcedures
from web_operation_agent_yudao.goal_compat.goal import YudaoGoalData
from web_operation_agent_yudao.rules.compiled_write_source import compile_yudao_write_catalog
from web_operation_agent_yudao.rules.ui_source import UiSource
from web_operation_agent_yudao.writes.convention_catalog import _prune_clean_flat_catalog
from web_operation_agent_yudao.writes.convention_writes import YudaoConventionWritePort
from web_operation_agent_yudao.writes.native_submit import YudaoSubmitPort
from web_operation_agent_yudao.writes.write_definitions import USER_RELATION
from web_operation_agent_yudao.writes.write_domain_ops import domain_op_tools
from web_operation_agent_yudao.writes.write_relations import resolve_relation
from web_operation_agent_yudao.writes.writes import NativeWriteHandler


def _live_context(actor_id: str = "1", tenant_id: str = "1") -> OperationContext:
    now_ms = int(time.time() * 1000)
    principal = PrincipalContext(
        schema_version=1,
        application_id="yudao",
        tenant_id=tenant_id,
        workspace_id="100",
        actor_id=actor_id,
        delegation_id="d1",
        issued_at=now_ms - 5000,
        expires_at=now_ms + 300_000,
        scopes=("yudao.write", "yudao.read"),
    )
    return OperationContext(principal, "session-p56-t14", "t-1", "op-1", principal.issued_at, principal.expires_at)


class _FakeGoalData:
    def __init__(self, docs: dict | None = None):
        self._docs = docs or {"paths": {}, "components": {"schemas": {}}}
        self.invalidated: list[frozenset[str]] = []

    def invalidate_reads(self, entities: frozenset[str]) -> None:
        self.invalidated.append(entities)


class P56T14Wave1Tests(unittest.TestCase):
    # ------------------------------------------------------------------
    # D1: Partition-enum searchable tables + unsearchable disclosure
    # ------------------------------------------------------------------
    def test_d1_partition_enum_tables_searchable_and_swept(self):
        def _page_op(tag: str, extra_params: list[dict]):
            return {
                "get": {
                    "tags": [f"管理后台 - {tag}"],
                    "parameters": [
                        {"name": "pageNo", "in": "query", "required": True, "schema": {"type": "integer"}},
                        {"name": "pageSize", "in": "query", "required": True, "schema": {"type": "integer"}},
                        *(
                            {"schema": {"type": "string"}, **p}
                            for p in extra_params
                        ),
                    ],
                    "responses": {
                        "200": {
                            "content": {
                                "*/*": {"schema": {"$ref": "#/components/schemas/CommonResultPage"}}
                            }
                        }
                    },
                }
            }

        docs = {
            "paths": {
                "/admin-api/product/spu/page": _page_op("商品 SPU", [
                    {"name": "tabType", "in": "query", "required": True},
                    {"name": "name", "in": "query", "required": False},
                ]),
                "/admin-api/wms/inventory/page": _page_op("WMS 库存", [
                    {"name": "type", "in": "query", "required": True},
                ]),
                "/admin-api/oa/file-node/page": _page_op("OA 文档", [
                    {"name": "scope", "in": "query", "required": True},
                    {"name": "name", "in": "query", "required": False},
                ]),
                "/admin-api/hrm/portal/performance/assessment/page": _page_op("绩效考核", [
                    {"name": "archived", "in": "query", "required": True},
                ]),
                "/admin-api/product/property/page": _page_op("商品属性", [
                    {"name": "status", "in": "query", "required": True},
                    {"name": "name", "in": "query", "required": False},
                ]),
                "/admin-api/product/property/value/page": _page_op("商品属性值", [
                    {"name": "status", "in": "query", "required": True},
                    {"name": "name", "in": "query", "required": False},
                ]),
                "/admin-api/custom/scoped/page": _page_op("上下文记录", [
                    {"name": "customContextKey", "in": "query", "required": True},
                ]),
            },
            "components": {
                "schemas": {
                    "Item": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "integer", "description": "编号"},
                            "name": {"type": "string", "description": "名称"},
                        },
                    },
                    "PageData": {
                        "type": "object",
                        "properties": {
                            "list": {"type": "array", "items": {"$ref": "#/components/schemas/Item"}},
                            "total": {"type": "integer"},
                        },
                    },
                    "CommonResultPage": {
                        "type": "object",
                        "properties": {"data": {"$ref": "#/components/schemas/PageData"}},
                    },
                }
            },
        }

        class _StubClient:
            def __init__(self):
                self.calls = []

            def get(self, path, **params):
                self.calls.append((path, dict(params)))
                if path.endswith(("simple-list", "list-all-simple")):
                    return []
                if path == "system/auth/get-permission-info":
                    return {
                        "menus": [
                            {"name": "商品", "path": "/product", "children": [
                                {"name": "商品 SPU", "path": "spu", "component": "product/spu/index"},
                                {"name": "商品属性", "path": "property", "component": "product/property/index"},
                                {"name": "商品属性值", "path": "property/value", "component": "product/property/value/index"},
                            ]},
                            {"name": "仓储", "path": "/wms", "children": [
                                {"name": "库存", "path": "inventory", "component": "wms/inventory/index"},
                            ]},
                            {"name": "办公", "path": "/oa", "children": [
                                {"name": "文档", "path": "file-node", "component": "oa/file-node/index"},
                            ]},
                            {"name": "人事", "path": "/hrm", "children": [
                                {"name": "绩效考核", "path": "portal/performance/assessment", "component": "hrm/portal/performance/assessment/index"},
                            ]},
                            {"name": "自定义", "path": "/custom", "children": [
                                {"name": "上下文记录", "path": "scoped", "component": "custom/scoped/index"},
                            ]},
                        ],
                        "permissions": [
                            "product:spu:query",
                            "wms:inventory:query",
                            "oa:file-node:query",
                            "hrm:portal:performance:assessment:query",
                            "hrm:performance-assessment:query",
                            "product:property:query",
                            "product:property-value:query",
                            "product:property:value:query",
                            "custom:scoped:query",
                        ],
                        "user": {"id": 1},
                    }
                if path == "product/spu/page" and params.get("tabType") == 1:
                    return {"list": [{"id": 77, "name": "工业传感器 Pro"}], "total": 1}
                return {"list": [], "total": 0}

        client = _StubClient()
        gd = YudaoGoalData(client, docs)
        gd.index()
        for ent in (
            "product/spu",
            "wms/inventory",
            "oa/file-node",
            "hrm/portal/performance/assessment",
            "product/property",
            "product/property/value",
        ):
            self.assertTrue(gd.name_searchable(ent, "测试"), f"expected searchable: {ent}")
        self.assertFalse(gd.name_searchable("custom/scoped", "测试"))
        unsearchable = dict(gd.unsearchable_required_entities(["custom/scoped"]))
        self.assertIn("custom/scoped", unsearchable)
        self.assertEqual(unsearchable["custom/scoped"], ("customContextKey",))

        hits = gd.find("product/spu", "工业传感器 Pro", limit=5)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].id, "77")
        tabs_queried = [p["tabType"] for path, p in client.calls if path == "product/spu/page"]
        self.assertEqual(tabs_queried, [0, 1, 2, 3, 4])

    # ------------------------------------------------------------------
    # D3: Multi-turn confirmation target inheritance & conflict rejection
    # ------------------------------------------------------------------
    def test_d3_conflicting_identifier_guard_allows_confirm_and_rejects_mismatch(self):
        fn = YudaoLoopProcedures._request_names_conflicting_identifier
        self.assertFalse(fn("确认，删掉吧", "SO-20261001", ("SO-20261001", "示例订单")))
        self.assertFalse(fn("确认删除 SO-20261001", "SO-20261001", ("SO-20261001",)))
        self.assertTrue(fn("删除 SO-20269999 吧", "SO-20261001", ("SO-20261001",)))
        self.assertTrue(fn("改删 ID 9988 那条", "1024", ("1024", "示例订单")))

    # ------------------------------------------------------------------
    # D4: Non-simple business view reads mapped; simple-list strictly excluded
    # ------------------------------------------------------------------
    def test_d4_native_submit_maps_non_simple_views_excludes_simple_and_prioritizes_route(self):
        docs = {
            "paths": {
                "/admin-api/oa/task/create": {"post": {}},
                "/admin-api/oa/task/published-page": {"get": {}},
                "/admin-api/oa/task/received-page": {"get": {}},
                "/admin-api/oa/task/simple-list": {"get": {}},
                "/admin-api/oa/task/list-all-simple": {"get": {}},
                "/admin-api/oa/schedule/create": {"post": {}},
                "/admin-api/oa/schedule/my-page": {"get": {}},
                "/admin-api/system/user/simple-list": {"get": {}},
            }
        }
        port = YudaoSubmitPort(SimpleNamespace(), _FakeGoalData(docs), lambda: docs)
        view_map = port._view_read_prefixes()
        self.assertEqual(view_map.get("/admin-api/oa/task/published-page"), "/admin-api/oa/task/")
        self.assertEqual(view_map.get("/admin-api/oa/task/received-page"), "/admin-api/oa/task/")
        self.assertEqual(view_map.get("/admin-api/oa/schedule/my-page"), "/admin-api/oa/schedule/")
        self.assertNotIn("/admin-api/oa/task/simple-list", view_map)
        self.assertNotIn("/admin-api/oa/task/list-all-simple", view_map)
        self.assertNotIn("/admin-api/system/user/simple-list", view_map)

        # Page route priority puts oa/task ahead of unrelated sidebar page reads
        obs = SimpleNamespace(
            url="http://localhost:40001/oa/task/list",
            title="任务列表",
            elements=(),
            page_read={"path": "/admin-api/oa/schedule/my-page", "total": 2, "rows": 2},
            page_route="/oa/task/list",
        )
        # Single unambiguous child-tab read must NOT be overridden by a conflicting parent page_route (P1-5)
        child_only = port.prefixes(
            [("/admin-api/oa/schedule/my-page", "")],
            mode="create",
            record_id="",
            page_route="/oa/task/list",
        )
        self.assertEqual(child_only, ("/admin-api/oa/schedule/",))

        # Multiple candidates disambiguated by page_route
        prefixes = port.prefixes(
            [("/admin-api/oa/schedule/my-page", ""), ("/admin-api/oa/task/published-page", "")],
            mode="create",
            record_id="",
            page_route="/oa/task/list",
        )
        self.assertTrue(prefixes)
        self.assertEqual(prefixes[0], "/admin-api/oa/task/")

    # ------------------------------------------------------------------
    # D6: draft_handoff conditional v-if field tolerance on radio/switch/combobox
    # ------------------------------------------------------------------
    def test_d6_draft_handoff_allows_conditional_fields_on_toggle_control_only(self):
        import json

        def _el(ref: str, name: str, role: str, val: str, field: str, extra: dict | None = None):
            attrs = {
                "field": field,
                "field_label": name,
                "value": val,
                "form_scope": "dialog:d1",
                "form_instance": "i1",
            }
            if extra:
                attrs.update(extra)
            return ElementRef(
                ref=ref,
                role=role,
                name=name,
                tag="input",
                epoch=1,
                attrs=attrs,
            )

        radio_opts = json.dumps([{"label": "全员", "value": "0"}, {"label": "指定成员", "value": "1"}])
        submit_btn = ElementRef(
            ref="e9",
            role="button",
            name="确定",
            tag="button",
            epoch=1,
            attrs={"form_scope": "dialog:d1", "form_instance": "i1"},
        )
        e_name = _el("e1", "名称", "textbox", "会议室A", "name")
        e_scope_before = _el("e2", "可见范围", "radiogroup", "全员", "bookingScope", {"radio_options": radio_opts})
        e_scope_after = _el("e2", "可见范围", "radiogroup", "指定成员", "bookingScope", {"radio_options": radio_opts})
        e_members = _el("e3", "成员列表", "combobox", "", "bookingUserIds")

        before_obs = PageObservation(
            schema_version=1,
            epoch=1,
            url="http://localhost/oa/room",
            title="新增",
            landmarks=[],
            elements=[e_name, e_scope_before, submit_btn],
        )
        after_with_vif = PageObservation(
            schema_version=1,
            epoch=1,
            url="http://localhost/oa/room",
            title="新增",
            landmarks=[],
            elements=[e_name, e_scope_after, e_members, submit_btn],
        )

        class _Ctx:
            def __init__(self, obs):
                self.obs = obs
                self.page = SimpleNamespace(
                    checkpoint=lambda: None,
                    handoff=lambda fields, submit: SimpleNamespace(
                        state="completed",
                        receipt=SimpleNamespace(command_id="cmd-1", data={}, error=None),
                    ),
                    scroll_into_view=lambda ref: None,
                )
                self.audit = lambda *a, **kw: None

        # Changing a radiogroup allows newly mounted conditional v-if field while keeping untouched fields equal
        res_ok = handoff_draft(
            _Ctx(after_with_vif),
            before_obs,
            [(field_identity(e_scope_after), "指定成员")],
            "确定",
        )
        self.assertEqual(res_ok.state, "completed")

        # Unchanged radiogroup + unexpected v-if field addition must still refuse (P1-3)
        after_unchanged_radio = PageObservation(
            schema_version=1,
            epoch=1,
            url="http://localhost/oa/room",
            title="新增",
            landmarks=[],
            elements=[e_name, e_scope_before, e_members, submit_btn],
        )
        res_unchanged = handoff_draft(
            _Ctx(after_unchanged_radio),
            before_obs,
            [(field_identity(e_scope_before), "全员")],
            "确定",
        )
        self.assertEqual(res_unchanged.state, "unverified")

        # Plain textbox-only edit must still refuse unexpected field additions
        e_name_after = _el("e1", "名称", "textbox", "会议室B", "name")
        after_txt_vif = PageObservation(
            schema_version=1,
            epoch=1,
            url="http://localhost/oa/room",
            title="新增",
            landmarks=[],
            elements=[e_name_after, e_scope_before, e_members, submit_btn],
        )
        res_bad = handoff_draft(
            _Ctx(after_txt_vif),
            before_obs,
            [(field_identity(e_name_after), "会议室B")],
            "确定",
        )
        self.assertEqual(res_bad.state, "unverified")

    # ------------------------------------------------------------------
    # D7: Module cues, profile/get recall, and ui_source DictTag + sibling Form/Detail
    # ------------------------------------------------------------------
    def test_d7_module_cues_profile_recall_and_ui_source_dict_tags(self):
        # 采购入库 is no longer ERP-exclusive; 仓库系统/仓储系统/收货单 recall WMS
        self.assertIn("wms", resolve_prompt_module_clues("在仓储系统查看采购入库和收货单"))
        self.assertIn("wms", resolve_prompt_module_clues("查看仓库系统库存情况"))
        self.assertNotIn("erp", resolve_prompt_module_clues("查采购入库收货单"))

        # search_api recalls system/user/profile/get for 当前登录用户/个人信息
        docs = {
            "paths": {
                "/admin-api/system/user/profile/get": {
                    "get": {"tags": ["管理后台 - 用户个人中心"], "summary": "获得登录用户信息", "parameters": []}
                }
            }
        }
        ak = ActorKnowledge(SimpleNamespace(get=lambda *a, **kw: {}), docs)
        hits = ak.search_api("当前登录用户个人信息")
        self.assertIn("system/user/profile/get", hits)

        # ui_source scans PascalCase <DictTag>, reversed attributes, and direct sibling Form/Detail
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src/utils").mkdir(parents=True)
            (root / "src/router/modules").mkdir(parents=True)
            (root / "src/router/modules/remaining.ts").write_text("export default []\n", encoding="utf-8")
            (root / "src/utils/dict.ts").write_text(
                """
                export enum DICT_TYPE {
                  OA_LEAVE_STATUS = 'oa_leave_status',
                  OA_URGENCY = 'oa_urgency',
                  OA_LEAVE_TYPE = 'oa_leave_type',
                  UNRELATED_SUB_STATUS = 'unrelated_sub_status',
                }
                """,
                encoding="utf-8",
            )
            (root / "src/api/oa/leave").mkdir(parents=True)
            (root / "src/api/oa/leave/index.ts").write_text(
                """
                export const getLeavePage = (params) => request.get({ url: '/oa/leave-apply/page', params })
                """,
                encoding="utf-8",
            )
            view_dir = root / "src/views/oa/leave"
            view_dir.mkdir(parents=True)
            (view_dir / "index.vue").write_text(
                """
                <template>
                  <el-table :data="list">
                    <el-table-column prop="status" label="状态">
                      <template #default="scope">
                        <DictTag :value="scope.row.status" :type="DICT_TYPE.OA_LEAVE_STATUS" />
                      </template>
                    </el-table-column>
                  </el-table>
                </template>
                <script setup>
                import * as LeaveApi from '@/api/oa/leave'
                LeaveApi.getLeavePage({})
                </script>
                """,
                encoding="utf-8",
            )
            (view_dir / "OaLeaveApplyForm.vue").write_text(
                """
                <template>
                  <el-form-item prop="urgency">
                    <el-select v-model="formData.urgency">
                      <el-option v-for="d in getIntDictOptions(DICT_TYPE.OA_URGENCY)" :key="d.value" />
                    </el-select>
                  </el-form-item>
                </template>
                """,
                encoding="utf-8",
            )
            (view_dir / "OaLeaveApplyDetail.vue").write_text(
                """
                <template>
                  <dict-tag :type="DICT_TYPE.OA_LEAVE_TYPE" :value="detail.type" />
                </template>
                """,
                encoding="utf-8",
            )
            (view_dir / "SubItemTable.vue").write_text(
                """
                <template>
                  <dict-tag :type="DICT_TYPE.UNRELATED_SUB_STATUS" :value="row.status" />
                </template>
                """,
                encoding="utf-8",
            )
            ui = UiSource.read(root)
            dicts = ui.views["oa/leave/index"].dicts
            self.assertEqual(dicts.get("status"), "oa_leave_status")
            self.assertEqual(dicts.get("urgency"), "oa_urgency")
            self.assertEqual(dicts.get("type"), "oa_leave_type")
            self.assertNotEqual(dicts.get("status"), "unrelated_sub_status")

    # ------------------------------------------------------------------
    # D9.1 & D9.2: MES structural FKs + scalar-array Create [] default & Update lossless gate
    # ------------------------------------------------------------------
    def test_d9_mes_structural_fk_binding_and_scalar_array_lossless_gate(self):
        docs = {
            "paths": {
                "/admin-api/mes/md/item/page": {"get": {"parameters": []}},
                "/admin-api/mes/md-client/page": {"get": {"parameters": []}},
                "/admin-api/mes/md-vendor/page": {"get": {"parameters": []}},
                "/admin-api/mes/pro/process/simple-list": {"get": {"parameters": []}},
                "/admin-api/mes/pro/work-order/create": {
                    "post": {
                        "tags": ["管理后台 - 生产工单"],
                        "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/WorkOrderReq"}}}},
                        "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultLong"}}}}},
                    }
                },
                "/admin-api/mes/pro/work-order/update": {
                    "put": {
                        "tags": ["管理后台 - 生产工单"],
                        "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/WorkOrderReq"}}}},
                        "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultBoolean"}}}}},
                    }
                },
                "/admin-api/mes/pro/work-order/get": {
                    "get": {
                        "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultWorkOrderResp"}}}}},
                    }
                },
                "/admin-api/oa/room/create": {
                    "post": {
                        "tags": ["管理后台 - 会议室"],
                        "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/RoomReq"}}}},
                        "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultLong"}}}}},
                    }
                },
                "/admin-api/oa/room/update": {
                    "put": {
                        "tags": ["管理后台 - 会议室"],
                        "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/RoomReq"}}}},
                        "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultBoolean"}}}}},
                    }
                },
                "/admin-api/oa/room/get": {
                    "get": {
                        "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultRoomResp"}}}}},
                    }
                },
                "/admin-api/oa/room-lossy/create": {
                    "post": {
                        "tags": ["管理后台 - 有损会议室"],
                        "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/RoomReq"}}}},
                        "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultLong"}}}}},
                    }
                },
                "/admin-api/oa/room-lossy/update": {
                    "put": {
                        "tags": ["管理后台 - 有损会议室"],
                        "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/RoomReq"}}}},
                        "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultBoolean"}}}}},
                    }
                },
                "/admin-api/oa/room-lossy/get": {
                    "get": {
                        "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultRoomLossyResp"}}}}},
                    }
                },
                "/admin-api/system/user/simple-list": {"get": {"parameters": []}},
            },
            "components": {
                "schemas": {
                    "CommonResultLong": {"type": "object", "properties": {"data": {"type": "integer"}}},
                    "CommonResultBoolean": {"type": "object", "properties": {"data": {"type": "boolean"}}},
                    "WorkOrderReq": {
                        "type": "object",
                        "required": ["code", "name", "productId", "vendorId"],
                        "properties": {
                            "id": {"type": "integer"},
                            "code": {"type": "string"},
                            "name": {"type": "string"},
                            "productId": {"type": "integer"},
                            "clientId": {"type": "integer"},
                            "vendorId": {"type": "integer"},
                        },
                    },
                    "CommonResultWorkOrderResp": {
                        "type": "object",
                        "properties": {"data": {"$ref": "#/components/schemas/WorkOrderReq"}},
                    },
                    "RoomReq": {
                        "type": "object",
                        "required": ["name", "fileUrls"],
                        "properties": {
                            "id": {"type": "integer"},
                            "name": {"type": "string"},
                            "fileUrls": {"type": "array", "items": {"type": "string"}},
                            "bookingUserIds": {"type": "array", "items": {"type": "integer"}},
                        },
                    },
                    "CommonResultRoomResp": {
                        "type": "object",
                        "properties": {"data": {"$ref": "#/components/schemas/RoomReq"}},
                    },
                    "RoomLossyResp": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "integer"},
                            "name": {"type": "string"},
                        },
                    },
                    "CommonResultRoomLossyResp": {
                        "type": "object",
                        "properties": {"data": {"$ref": "#/components/schemas/RoomLossyResp"}},
                    },
                }
            },
        }
        raw = compile_yudao_write_catalog(
            docs=docs,
            source=None,
            ui=None,
            dedicated_creates=frozenset(),
            dedicated_updates=frozenset(),
            dedicated_statuses=frozenset(),
            ui_metadata_fn=lambda *a, **kw: ({}, {}, {}),
            enable_cat5_master_detail_creates=True,
        )
        cf = _prune_clean_flat_catalog(raw)
        # MES work-order enters clean_flat Create & Update with structural FK bindings
        self.assertIn("mes/pro/work-order", cf["creates"])
        self.assertIn("mes/pro/work-order", cf["updates"])
        wo_fks = {f.name: f.reference_entity for f in cf["creates"]["mes/pro/work-order"].fields}
        self.assertEqual(wo_fks["productId"], "mes/md/item")
        self.assertEqual(wo_fks["clientId"], "mes/md-client")
        self.assertEqual(wo_fks["vendorId"], "mes/md-vendor")

        # Optional attachment string_array gets default [] on Create
        room_defaults = {d.field: d.value for d in cf["creates"]["oa/room"].defaults}
        self.assertEqual(room_defaults.get("fileUrls"), [])
        # Lossless room gets both Create and Update
        self.assertIn("oa/room", cf["creates"])
        self.assertIn("oa/room", cf["updates"])
        # Lossy room (GET omits fileUrls/bookingUserIds) is strictly Create-only
        self.assertIn("oa/room-lossy", cf["creates"])
        self.assertNotIn("oa/room-lossy", cf["updates"])

        # Empty/missing update_get_props must fail closed for scalar-array updates (P1-7)
        cf_no_get_props = _prune_clean_flat_catalog({**raw, "update_get_props": {}})
        self.assertNotIn("oa/room", cf_no_get_props["updates"])

    # ------------------------------------------------------------------
    # D9.3: Self-user resolution via system/user/profile/get
    # ------------------------------------------------------------------
    def test_d9_self_user_resolution_across_relations_and_convention_writes(self):
        class _SelfClient:
            def __init__(self):
                self.calls = []

            def get(self, path, **params):
                self.calls.append(path)
                if path == "system/user/profile/get":
                    return {"id": 42, "nickname": "林知行", "username": "linzx", "deptName": "研发部"}
                if path == "system/user/simple-list":
                    return [
                        {"id": 42, "nickname": "林知行", "deptName": "研发部"},
                        {"id": 99, "nickname": "其他员工", "deptName": "市场部"},
                    ]
                return {}

        client = _SelfClient()
        for alias in ("我自己", "本人", "当前用户", "当前登录用户"):
            rel = resolve_relation(client, USER_RELATION, alias)
            self.assertEqual(rel["id"], 42)
            self.assertEqual(rel["name"], "林知行")
        self.assertIn("system/user/profile/get", client.calls)

        port = YudaoConventionWritePort(
            client,
            _FakeGoalData({"paths": {"/admin-api/system/user/simple-list": {"get": {}}}}),
        )
        for alias in ("我自己", "本人", "当前用户", "当前登录用户"):
            uid, lbl, _binding = port._resolve_single_ref("system/user", alias)
            self.assertEqual(uid, 42)
            self.assertEqual(lbl, "林知行")

    # ------------------------------------------------------------------
    # D9.4: Lossless-merge readback tests for the 3 new domain write ops
    # ------------------------------------------------------------------
    def test_d9_system_user_update_passwordless_lossless_merge(self):
        state = {
            "user": {
                "id": 10,
                "username": "zhangsan",
                "nickname": "张三",
                "remark": "原备注",
                "deptId": 101,
                "postIds": [1, 2],
                "email": "zs@example.com",
                "mobile": "13800138000",
                "sex": 1,
                "avatar": "https://img.example/u10.png",
            },
            "put_bodies": [],
            "mutate_post_ids_on_write": False,
        }

        class _Client:
            tenant = "1"

            def get(self, path, **params):
                if path == "system/auth/get-permission-info":
                    return {"user": {"id": 1, "nickname": "管理员"}}
                if path == "system/user/page":
                    return {"list": [dict(state["user"])], "total": 1}
                if path == "system/user/get":
                    return dict(state["user"])
                if path == "system/dept/simple-list":
                    return [{"id": 101, "name": "研发部"}, {"id": 102, "name": "产品部"}]
                if path == "system/post/simple-list":
                    return [{"id": 1, "name": "工程师"}, {"id": 2, "name": "架构师"}]
                return {}

            def write_once(self, method, path, *, body, params, operation):
                state["put_bodies"].append((method, path, dict(body)))
                for k, v in body.items():
                    if k != "id":
                        state["user"][k] = v
                if state["mutate_post_ids_on_write"]:
                    state["user"]["postIds"] = []
                return True

        client = _Client()
        tools = {t.name: t for t in domain_op_tools(client, _FakeGoalData(), NativeWriteHandler)}
        op = tools["system_user_update"]
        ctx = _live_context()

        # Password change must be refused
        with self.assertRaises(BusinessToolRequestError):
            op.handler.prepare({"target": "张三", "changes": {"password": "secret"}}, context=ctx)

        spec = op.handler.prepare({"target": "13800138000", "changes": {"deptId": "产品部", "remark": "转岗产品", "postIds": [1, 2, 1]}}, context=ctx)
        self.assertNotIn("password", spec.args["body"])
        self.assertEqual(spec.args["body"]["postIds"], [1, 2])
        res = op.handler.dispatch(spec.args, context=ctx)
        self.assertTrue(res.content["verified"])
        self.assertEqual(state["user"]["deptId"], 102)
        self.assertEqual(state["user"]["postIds"], [1, 2])
        self.assertNotIn("password", state["put_bodies"][-1][2])

        # If server drops postIds on write, readback MUST fail indeterminate (zero-loss gate)
        state["mutate_post_ids_on_write"] = True
        spec2 = op.handler.prepare({"target": "张三", "changes": {"remark": "二次修改"}}, context=ctx)
        with self.assertRaises(BusinessMutationIndeterminate):
            op.handler.dispatch(spec2.args, context=ctx)

    def test_d9_product_spu_update_preserves_skus_sliders_and_delivery_types(self):
        orig_skus = [
            {
                "id": 9001,
                "name": "",
                "price": 19900,
                "marketPrice": 25900,
                "costPrice": 12000,
                "barCode": "SKU-001",
                "picUrl": "https://img.example/sku1.png",
                "stock": 50,
                "weight": 1.2,
                "volume": 0.5,
                "firstBrokeragePrice": 500,
                "secondBrokeragePrice": 200,
                "properties": [{"propertyId": 1, "propertyName": "颜色", "valueId": 10, "valueName": "深空灰"}],
            }
        ]
        state = {
            "spu": {
                "id": 601,
                "name": "无线传感器",
                "keyword": "传感器",
                "introduction": "工业级无线传感器",
                "description": "<p>详情</p>",
                "categoryId": 12,
                "brandId": 3,
                "picUrl": "https://img.example/cover.png",
                "sliderPicUrls": ["https://img.example/s1.png", "https://img.example/s2.png"],
                "sort": 10,
                "specType": True,
                "deliveryTypes": [1, 2],
                "deliveryTemplateId": 5,
                "giveIntegral": 20,
                "subCommissionType": False,
                "virtualSalesCount": 15,
                "salesCount": 8,
                "browseCount": 120,
                "status": 1,
                "price": 19900,
                "marketPrice": 25900,
                "costPrice": 12000,
                "stock": 50,
                "skus": [dict(orig_skus[0])],
            },
            "corrupt_skus": False,
        }

        class _Client:
            tenant = "1"

            def get(self, path, **params):
                if path == "system/auth/get-permission-info":
                    return {"user": {"id": 1, "nickname": "管理员"}}
                if path == "product/spu/page":
                    if params.get("tabType") == 0:
                        return {"list": [{"id": 601, "name": state["spu"]["name"]}], "total": 1}
                    return {"list": [], "total": 0}
                if path == "product/spu/get-detail":
                    return dict(state["spu"], skus=[dict(s) for s in state["spu"]["skus"]])
                return {}

            def write_once(self, method, path, *, body, params, operation):
                for k, v in body.items():
                    if k != "id":
                        state["spu"][k] = v
                if state["corrupt_skus"]:
                    state["spu"]["skus"] = []
                return True

        client = _Client()
        tools = {t.name: t for t in domain_op_tools(client, _FakeGoalData(), NativeWriteHandler)}
        op = tools["product_spu_update"]
        ctx = _live_context()

        spec = op.handler.prepare({"target": "无线传感器", "changes": {"sort": 88, "keyword": "高精度传感器"}}, context=ctx)
        body = spec.args["body"]
        self.assertEqual(len(body["skus"]), 1)
        self.assertEqual(body["sliderPicUrls"], ["https://img.example/s1.png", "https://img.example/s2.png"])
        self.assertEqual(body["deliveryTypes"], [1, 2])
        res = op.handler.dispatch(spec.args, context=ctx)
        self.assertTrue(res.content["verified"])
        self.assertEqual(state["spu"]["sort"], 88)
        self.assertEqual(state["spu"]["skus"][0]["barCode"], "SKU-001")

        # If backend drops skus on update, post-write verification MUST raise BusinessMutationIndeterminate
        state["corrupt_skus"] = True
        spec2 = op.handler.prepare({"target": "无线传感器", "changes": {"sort": 99}}, context=ctx)
        with self.assertRaises(BusinessMutationIndeterminate):
            op.handler.dispatch(spec2.args, context=ctx)

    def test_d9_promotion_coupon_send_dispatches_and_verifies_member_coupon_increment(self):
        state = {
            "coupons": [{"id": 500, "templateId": 11, "userId": 201}],
            "skip_user_due_to_limit": False,
        }

        class _Client:
            tenant = "1"

            def get(self, path, **params):
                if path == "system/auth/get-permission-info":
                    return {"user": {"id": 1, "nickname": "管理员"}}
                if path == "promotion/coupon-template/page":
                    return {"list": [{"id": 11, "name": "秋季采购券", "status": 0}], "total": 1}
                if path == "promotion/coupon-template/get":
                    return {"id": 11, "name": "秋季采购券", "status": 0}
                if path == "member/user/page":
                    return {
                        "list": [
                            {"id": 201, "nickname": "陈晓明", "mobile": "13900000001"},
                            {"id": 202, "nickname": "王丽丽", "mobile": "13900000002"},
                        ],
                        "total": 2,
                    }
                if path == "member/user/get":
                    uid = params.get("id")
                    return {"id": uid, "nickname": "陈晓明" if uid == 201 else "王丽丽"}
                if path == "promotion/coupon/page":
                    rows = [c for c in state["coupons"] if c["templateId"] == params.get("templateId")]
                    return {"list": rows, "total": len(rows)}
                return {}

            def write_once(self, method, path, *, body, params, operation):
                if not state["skip_user_due_to_limit"]:
                    next_id = max(c["id"] for c in state["coupons"]) + 1
                    for uid in body["userIds"]:
                        state["coupons"].append({"id": next_id, "templateId": body["templateId"], "userId": uid})
                        next_id += 1
                return True

        client = _Client()
        tools = {t.name: t for t in domain_op_tools(client, _FakeGoalData(), NativeWriteHandler)}
        op = tools["promotion_coupon_send"]
        ctx = _live_context()

        spec = op.handler.prepare({"template": "秋季采购券", "users": ["13900000001", "王丽丽"]}, context=ctx)
        self.assertEqual(spec.args["body"], {"templateId": 11, "userIds": [201, 202]})
        res = op.handler.dispatch(spec.args, context=ctx)
        self.assertTrue(res.content["verified"])
        self.assertEqual(res.content["coupon_ids"], [501, 502])

        # Silent take-limit skip without new coupon must raise BusinessMutationIndeterminate
        state["skip_user_due_to_limit"] = True
        spec2 = op.handler.prepare({"template": "秋季采购券", "users": ["陈晓明"]}, context=ctx)
        with self.assertRaises(BusinessMutationIndeterminate):
            op.handler.dispatch(spec2.args, context=ctx)

    def test_step2a_delete_ids_guard_and_delete_readback_verification(self):
        from web_operation_agent.execution.native_submit import NativeSubmitMixin
        from web_operation_agent_yudao.host.guard_proxy import _write_ids

        # Single ids=<int> extracts record id; multi-id ids=1,2 does not bind as one record
        self.assertEqual(
            _write_ids(b"", b'{"code":0,"data":true}', "/admin-api/erp/purchase-order/delete?ids=998168"),
            ("998168", ""),
        )
        self.assertEqual(
            _write_ids(b"", b'{"code":0,"data":true}', "/admin-api/erp/purchase-order/delete?ids=1,2"),
            ("", ""),
        )

        # DELETE readback succeeds only when same-actor read_record confirms absence
        class _Ledger:
            def __init__(self):
                self.events = []

            def append(self, event, **fields):
                self.events.append((event, fields))

        class _Port:
            def __init__(self, record_after):
                self._record_after = record_after

            def user_write_mark(self):
                return 1

            def user_write_event(self, prefixes, record_id, mark, create=False):
                return {
                    "method": "DELETE",
                    "path": "/admin-api/erp/purchase-order/delete",
                    "prefix": "/admin-api/erp/purchase-order/",
                    "status": 200,
                    "accepted": True,
                    "record_id": "998168",
                }

            def read_record(self, prefixes, record_id):
                return self._record_after

        class _Host(NativeSubmitMixin):
            def __init__(self, port):
                self.native_submit = port
                self.handoff_wait_seconds = 1.0
                self.approvals = None

        # Case 1: record absent -> verified deletion
        host_ok = _Host(_Port(None))
        s_ok = SimpleNamespace(step=1, ledger=_Ledger())
        turn_ok = {
            "handoff_button": "删除",
            "handoff_target_key": "row-1",
            "handoff_mark": 1,
            "submit_targets": {
                "row-1": {
                    "kind": "row",
                    "record_id": "998168",
                    "prefixes": ("/admin-api/erp/purchase-order/",),
                },
            },
        }
        msg_ok = host_ok._await_handoff_press(s_ok, turn_ok)
        self.assertEqual(turn_ok["handoff_wait_outcome"], "verified")
        self.assertIn("已不存在", msg_ok)
        self.assertTrue(any(ev == "handoff_wait_result" and f.get("readback_verified") is True and f.get("deleted") is True for ev, f in s_ok.ledger.events))

        # Case 2: record still present -> fail closed readback_failed
        host_still = _Host(_Port({"id": 998168, "no": "CGDD001"}))
        s_still = SimpleNamespace(step=1, ledger=_Ledger())
        turn_still = {
            "handoff_button": "删除",
            "handoff_target_key": "row-1",
            "handoff_mark": 1,
            "submit_targets": {
                "row-1": {
                    "kind": "row",
                    "record_id": "998168",
                    "prefixes": ("/admin-api/erp/purchase-order/",),
                },
            },
        }
        msg_still = host_still._await_handoff_press(s_still, turn_still)
        self.assertEqual(turn_still["handoff_wait_outcome"], "readback_failed")
        self.assertIn("仍看到记录", msg_still)

    def test_step2a_erp_product_resolver_uses_direct_id_and_name_filter(self):
        from web_operation_agent_yudao.writes.write_domain_ops import _resolve_product_and_unit

        class _Client:
            def get(self, path, **params):
                if path == "erp/product/get" and params.get("id") == 998648:
                    return {"id": 998648, "name": "正则尼龙电缆拖链 4×12 mm", "unitId": 5}
                if path == "erp/product/page":
                    if params.get("name") == "正则尼龙电缆拖链 4×12 mm":
                        return {"list": [{"id": 998648, "name": "正则尼龙电缆拖链 4×12 mm", "unitId": 5}], "total": 1}
                    # Unfiltered page 1 has unrelated top-100 rows
                    return {"list": [{"id": 1003180, "name": "星澜温湿度传感器 TH-440", "unitId": 2}], "total": 250}
                return {}

        c = _Client()
        prod1, uid1 = _resolve_product_and_unit(c, "正则尼龙电缆拖链 4×12 mm")
        self.assertEqual((prod1["id"], uid1), (998648, 5))
        prod2, uid2 = _resolve_product_and_unit(c, "正则尼龙电缆拖链 4×12 mm（ID=998648）")
        self.assertEqual((prod2["id"], uid2), (998648, 5))

    def test_wave2b_find_record_hub_options_no_valueerror_and_same_name_create_guard(self):
        from collections import OrderedDict
        from contextlib import nullcontext
        from web_operation_agent.business.write_service import OperationOutcome
        from web_operation_agent.business.tools.contracts import BusinessToolResult
        from web_operation_agent.execution.model_loop_contracts import LoopToolResult
        from web_operation_agent_yudao.executor.slim_loop import YudaoTurnExecutor

        # 1. Cross-module hub_options in find_record must NOT crash LoopToolResult.__post_init__
        class _FakeProcs(YudaoLoopProcedures):
            def __init__(self):
                self.knowledge = SimpleNamespace(
                    client=None,
                    handoffs=SimpleNamespace(redact=lambda v: v),
                    turn_targets={},
                    resolve_entity_display_key=lambda ent: ent,
                    page_path=lambda p: p,
                    _names=lambda _p: {},
                    list_api=lambda _e: "",
                )
                self.goal_port = SimpleNamespace(
                    data=SimpleNamespace(
                        _entities={
                            "crm/customer": SimpleNamespace(label="CRM 客户"),
                            "erp/supplier": SimpleNamespace(label="ERP 供应商"),
                        },
                        find=lambda *_a, **_kw: [],
                    ),
                    index=lambda **_kw: SimpleNamespace(
                        entities=[
                            SimpleNamespace(key="crm/customer", label="CRM 客户", aliases=()),
                            SimpleNamespace(key="erp/supplier", label="ERP 供应商", aliases=()),
                        ],
                        pages=[
                            SimpleNamespace(key="/crm/customer", title="客户管理", label="客户管理", breadcrumb="/crm/customer", entity="crm/customer"),
                            SimpleNamespace(key="/erp/supplier", title="供应商信息", label="供应商信息", breadcrumb="/erp/supplier", entity="erp/supplier"),
                        ],
                    ),
                    records_named=lambda name, **_kw: (
                        ("crm/customer", (("998535", "杭州知澄锦程工业技术有限公司", "/crm/customer/detail/998535"),)),
                        ("erp/supplier", (("998100", "杭州知澄锦程工业技术有限公司", "/erp/supplier/detail/998100"),)),
                    ),
                )
                self.origin = "http://localhost:40001"
                self.turn_context = SimpleNamespace(
                    current_request="修改杭州知澄锦程工业技术有限公司备注",
                    earlier_requests=(),
                    ordinal_binding=None,
                    prefix_limit="",
                    actor_reads=None,
                    turn_tables=None,
                    explicit_sort=False,
                )
                self.conventions = ()
                self._publish_step = None
                self._check_fired = None
                self._check_opening_drops = None
                self._check_edit_ambiguity = None
                self.writes_enabled = False
                self.enable_domain_packs = True

            def _bound_reads(self, *_a, **_kw):
                return SimpleNamespace(
                    index=lambda **_kw: self.goal_port.index(),
                )

        fp = _FakeProcs()
        pturn: dict = {}
        fp.turn_context.executor_turn = pturn
        fake_s = SimpleNamespace(
            operation=SimpleNamespace(require_live=lambda **_kw: None),
            obs=SimpleNamespace(page_route="/index", url="http://localhost:40001/index"),
            measure=lambda _k: nullcontext(),
            page=SimpleNamespace(checkpoint=lambda: None),
            progress=lambda *_a, **_kw: None,
        )
        res = fp._tool(fake_s, "find_record", {"name": "杭州知澄锦程工业技术有限公司"}, {"reads": [], "marked": "", "trace": [], "touched": []})
        self.assertEqual(res.state, "completed")
        self.assertEqual(res.input_options, ())
        self.assertTrue(pturn.get("pending_tool_input_options"))

        # Concurrent prepare_read + commit_read path also succeeds without ValueError
        prep = fp.prepare_read("find_record", {"name": "杭州知澄锦程工业技术有限公司"}, observation=fake_s.obs, operation=fake_s.operation)
        self.assertTrue(prep.get("hub_options"))
        pturn2: dict = {}
        fp.turn_context.executor_turn = pturn2
        res2 = fp.commit_read(
            "find_record",
            prep,
            {"name": "杭州知澄锦程工业技术有限公司"},
            SimpleNamespace(
                operation=fake_s.operation,
                page=SimpleNamespace(checkpoint=lambda: None),
                progress=lambda *_a, **_kw: None,
            ),
        )
        self.assertEqual(res2.state, "completed")
        self.assertEqual(res2.input_options, ())
        self.assertTrue(pturn2.get("pending_tool_input_options"))

        # 2. Same-session same-name create guard catches cross-turn field supplement
        ex = object.__new__(YudaoTurnExecutor)
        ex._verified_creates = OrderedDict()
        ex.channel = SimpleNamespace(session_id="sess-w1-004")
        ex.conversation_state = SimpleNamespace(conversation_id="sess-w1-004", model_context=lambda: {"prior_turns": ["u1"]})
        ex.turn_context = SimpleNamespace(current_request="手机号13720261004 不是关键决策人 直接建就行")
        s1 = SimpleNamespace(message=SimpleNamespace(text="加个新联系人周明轩 职务采购总监", session_id="sess-w1-004"))
        ok_res = LoopToolResult(
            "ok",
            kind="write",
            state="completed",
            dispatch="acknowledged",
            write_outcome=OperationOutcome(
                state="completed",
                result=BusinessToolResult(
                    content={"verified": True, "record_id": "1008551"},
                    audit={"verified": True},
                ),
            ),
        )
        ex._record_verified_create(
            s1,
            "crm_contact_create",
            {"name": "周明轩", "customer": "远辰益诚", "post": "采购总监"},
            ok_res,
            turn={},
        )
        s2 = SimpleNamespace(message=SimpleNamespace(text="手机号13720261004 不是关键决策人 直接建就行", session_id="sess-w1-004"))
        refused = ex._precheck_propose(
            s2, None, "crm_contact_create",
            {"name": "周明轩", "customer": "远辰益诚", "mobile": "13720261004", "master": False},
            {},
        )
        self.assertIsNotNone(refused)
        self.assertEqual(refused.error_code, "duplicate_create_same_name_in_session")
        self.assertIn("1008551", refused.feedback)
        self.assertFalse(ex._is_recoverable_st_failure("propose_operation", refused))
        # Different name allowed
        self.assertIsNone(ex._check_duplicate_verified_create(s2, "crm_contact_create", {"name": "李四", "customer": "远辰益诚"}, turn={}))
        # Explicit repeat request allowed
        ex.turn_context = SimpleNamespace(current_request="再建一条同名联系人")
        self.assertIsNone(ex._check_duplicate_verified_create(s2, "crm_contact_create", {"name": "周明轩", "customer": "远辰益诚", "mobile": "13720261004"}, turn={}))

    def test_wave2c_fix_c_noun_label_and_uncertain_update(self):
        from collections import OrderedDict
        from web_operation_agent_yudao.executor.page_module_context import (
            check_hub_cross_module_write_ambiguity,
            prioritize_find_record_hits,
        )
        from web_operation_agent_yudao.executor.slim_loop import YudaoTurnExecutor

        hub_obs = SimpleNamespace(page_route="/index", url="http://localhost:40001/index", elements=())
        labels = {"crm/product": "CRM 产品", "erp/product": "ERP 产品", "wms/item": "WMS 商品"}
        hits = [
            ("crm/product", (("117", "瑞川黄铜快插接头 Φ6 / G20", ""),)),
            ("erp/product", (("998177", "瑞川黄铜快插接头 Φ6 / G20", ""),)),
            ("wms/item", (("117", "瑞川黄铜快插接头 Φ6 / G20", ""),)),
        ]
        # 1. "商品" uniquely resolves to wms/item among (crm/product, erp/product, wms/item)
        ordered, primary, banner, opts = prioritize_find_record_hits(
            hits,
            name="瑞川黄铜快插接头 Φ6 / G20",
            obs_or_route=hub_obs,
            prompt="瑞川黄铜快插接头 Φ6 / G20 这个商品帮我把备注改一下",
            labels=labels,
        )
        self.assertEqual(ordered[0][0], "wms/item")
        self.assertEqual([ent for ent, _ in primary], ["wms/item"])
        self.assertEqual(opts, [])
        self.assertIn("WMS 商品", banner)

        # 2. "产品" matches BOTH crm/product & erp/product -> stays ambiguous with options
        _, _, _, opts_prod = prioritize_find_record_hits(
            hits,
            name="瑞川黄铜快插接头 Φ6 / G20",
            obs_or_route=hub_obs,
            prompt="瑞川黄铜快插接头 Φ6 / G20 这个产品帮我把备注改一下",
            labels=labels,
        )
        self.assertGreaterEqual(len(opts_prod), 2)

        # 3. Proposing erp/product update when prompt said "商品" refuses & redirects to wms/item
        amb_redirect = check_hub_cross_module_write_ambiguity(
            entity="erp/product",
            is_create=False,
            target_name="瑞川黄铜快插接头 Φ6 / G20",
            obs_or_route=hub_obs,
            current_request="改哪个模块的记录、是覆盖还是追加我不清楚",
            earlier_requests=("瑞川黄铜快插接头 Φ6 / G20 这个商品帮我把备注改一下",),
            sibling_record_checker=lambda sib, _nm: sib in {"crm/product", "wms/item"},
            labels=labels,
        )
        self.assertIsNotNone(amb_redirect)
        self.assertEqual(amb_redirect[1], ())
        self.assertIn("wms/item", amb_redirect[0])

        # 4. Uncertain Turn 2 reply with no noun resolution and no convention match fails closed
        ex = object.__new__(YudaoTurnExecutor)
        ex._verified_creates = OrderedDict()
        ex._earlier_words = ("把瑞川这个物件备注改了",)
        ex.channel = SimpleNamespace(session_id="sess-w1-014")
        ex.conversation_state = SimpleNamespace(conversation_id="sess-w1-014")
        ex.turn_context = SimpleNamespace(
            current_request="改哪个模块的记录我不清楚",
            earlier_requests=("把瑞川这个物件备注改了",),
        )
        ex.knowledge = SimpleNamespace(turn_targets={})
        ex.goal_port = SimpleNamespace(
            data=SimpleNamespace(
                _entities={
                    "erp/product": SimpleNamespace(label="ERP 产品"),
                    "wms/item": SimpleNamespace(label="WMS 商品"),
                },
                find=lambda ent, nm, limit=6: [SimpleNamespace(id="117", name="瑞川黄铜快插接头 Φ6 / G20")] if ent == "wms/item" else [],
            )
        )
        s_uncertain = SimpleNamespace(obs=hub_obs, message=SimpleNamespace(text="改哪个模块的记录我不清楚"))
        refused = ex._check_hub_write_ambiguity(
            s_uncertain,
            "erp_product_update",
            {"target": "瑞川黄铜快插接头 Φ6 / G20", "changes": {"remark": "新备注"}},
            turn={},
        )
        self.assertIsNotNone(refused)
        self.assertEqual(refused.state, "refused")
        self.assertEqual(refused.error_code, "unresolved_module_ambiguity")
        self.assertFalse(ex._is_recoverable_st_failure("propose_operation", refused))

        # 5. Create bm1-036 "不清楚" behavior remains intact
        self.assertIsNone(
            check_hub_cross_module_write_ambiguity(
                entity="crm/customer",
                is_create=True,
                supplied_keys={"name", "mobile"},
                obs_or_route=hub_obs,
                current_request="这个我不清楚",
                earlier_requests=("帮我新建个客户南星智能科技有限公司",),
            )
        )

    def test_wave2c_fix_d_ungrounded_kind_and_multi_read_guard(self):
        from collections import OrderedDict
        from contextlib import nullcontext
        from web_operation_agent_yudao.executor.slim_loop import YudaoTurnExecutor

        # 1. find_record drops ungrounded kind="客户" and returns both ERP 客户 & ERP 供应商 in hub_options
        seen_entities_arg = []

        all_hits = (
            ("crm/customer", (("998327", "杭州知澄锦程工业技术有限公司", ""),)),
            ("erp/customer", (("998191", "杭州知澄锦程工业技术有限公司", ""),)),
            ("erp/supplier", (("998163", "杭州知澄锦程工业技术有限公司", ""),)),
        )

        class _FakeProcs(YudaoLoopProcedures):
            def __init__(self):
                self.knowledge = SimpleNamespace(
                    client=None,
                    handoffs=SimpleNamespace(redact=lambda v: v),
                    turn_targets={},
                    resolve_entity_display_key=lambda ent: ent,
                    page_path=lambda p: p,
                    _names=lambda _p: {},
                    list_api=lambda _e: "",
                )
                self.goal_port = SimpleNamespace(
                    data=SimpleNamespace(
                        _entities={
                            "crm/customer": SimpleNamespace(label="CRM 客户"),
                            "erp/customer": SimpleNamespace(label="ERP 客户"),
                            "erp/supplier": SimpleNamespace(label="ERP 供应商"),
                        },
                        find=lambda *_a, **_kw: [],
                    ),
                    index=lambda **_kw: SimpleNamespace(
                        entities=[
                            SimpleNamespace(key="crm/customer", label="CRM 客户", aliases=()),
                            SimpleNamespace(key="erp/customer", label="ERP 客户", aliases=()),
                            SimpleNamespace(key="erp/supplier", label="ERP 供应商", aliases=()),
                        ],
                        pages=[
                            SimpleNamespace(key="/crm/customer", title="客户管理", label="客户管理", breadcrumb="/crm/customer", entity="crm/customer"),
                            SimpleNamespace(key="/erp/sale/customer", title="客户信息", label="客户信息", breadcrumb="/erp/sale/customer", entity="erp/customer"),
                            SimpleNamespace(key="/erp/purchase/supplier", title="供应商信息", label="供应商信息", breadcrumb="/erp/purchase/supplier", entity="erp/supplier"),
                        ],
                    ),
                    records_named=lambda name, **kw: (
                        seen_entities_arg.append(kw.get("entities")),
                        tuple(
                            item for item in all_hits
                            if not kw.get("entities") or item[0] in kw["entities"]
                        ),
                    )[1],
                )
                self.origin = "http://localhost:40001"
                self.turn_context = SimpleNamespace(
                    current_request="先帮我看看杭州知澄锦程工业技术有限公司现在的联系人和电话是谁",
                    earlier_requests=(),
                    ordinal_binding=None,
                    prefix_limit="",
                    actor_reads=None,
                    turn_tables=None,
                    explicit_sort=False,
                    executor_turn={},
                )
                self.conventions = ()
                self._publish_step = None
                self._check_fired = None
                self._check_opening_drops = None
                self._check_edit_ambiguity = None
                self.writes_enabled = False
                self.enable_domain_packs = True

            def _bound_reads(self, *_a, **_kw):
                return SimpleNamespace(index=lambda **_kw: self.goal_port.index())

        fp = _FakeProcs()
        pturn: dict = {}
        fp.turn_context.executor_turn = pturn
        fake_s = SimpleNamespace(
            operation=SimpleNamespace(require_live=lambda **_kw: None),
            obs=SimpleNamespace(page_route="/index", url="http://localhost:40001/index"),
            measure=lambda _k: nullcontext(),
            page=SimpleNamespace(checkpoint=lambda: None),
            progress=lambda *_a, **_kw: None,
        )
        res = fp._tool(fake_s, "find_record", {"name": "杭州知澄锦程工业技术有限公司", "kind": "客户"}, {"reads": [], "marked": "", "trace": [], "touched": []})
        self.assertEqual(res.state, "completed")
        # Ungrounded kind="客户" triggered global expansion -> entities=None after scoped hits
        self.assertEqual(seen_entities_arg, [("crm/customer", "erp/customer"), None])
        labels = [o["label"] for o in pturn.get("pending_tool_input_options") or ()]
        self.assertTrue(any("ERP 客户" in lbl for lbl in labels))
        self.assertTrue(any("ERP 供应商" in lbl for lbl in labels))

        # 2. Multi-read unmentioned-target guard blocks silent selection among 2 read CRM contacts
        ex = object.__new__(YudaoTurnExecutor)
        ex._verified_creates = OrderedDict()
        ex._earlier_words = ("先帮我看看杭州知澄锦程工业技术有限公司现在的联系人和电话是谁",)
        ex.channel = SimpleNamespace(session_id="sess-w1-008")
        ex.conversation_state = SimpleNamespace(conversation_id="sess-w1-008")
        store = SimpleNamespace(
            tables={"t1": {"path": "/admin-api/crm/contact/list-by-customer"}},
            table_rows={"t1": [{"id": 998535, "name": "余清安"}, {"id": 998536, "name": "邵若文"}]},
        )
        ex.turn_context = SimpleNamespace(
            current_request="联系人还是他 不过手机号换成13520261008了 帮我改一下",
            earlier_requests=("先帮我看看杭州知澄锦程工业技术有限公司现在的联系人和电话是谁",),
            ordinal_binding=None,
            turn_tables=(store, "2026-10-25", "Asia/Shanghai"),
        )
        ex.knowledge = SimpleNamespace(turn_targets={"/admin-api/crm/contact": {"998535", "998536"}})
        ex.goal_port = SimpleNamespace(data=None)
        s_w8 = SimpleNamespace(message=SimpleNamespace(text="联系人还是他 不过手机号换成13520261008了 帮我改一下"))

        blocked = ex._check_same_module_target_ambiguity(
            s_w8, "crm_contact_update", {"target": "余清安（ID=998535）", "changes": {"mobile": "13520261008"}}, turn={}
        )
        self.assertIsNotNone(blocked)
        self.assertEqual(blocked.state, "needs_input")
        self.assertEqual(blocked.error_code, "ambiguous_same_module_target")
        self.assertGreaterEqual(len(blocked.input_options), 2)

        # Allowed when user names "余清安"
        ex.turn_context.current_request = "把余清安手机号换成13520261008"
        self.assertIsNone(
            ex._check_same_module_target_ambiguity(
                s_w8, "crm_contact_update", {"target": "余清安（ID=998535）", "changes": {"mobile": "13520261008"}}, turn={}
            )
        )
        # Allowed when user specifies ID=998535
        ex.turn_context.current_request = "把编号 998535 手机号换成13520261008"
        self.assertIsNone(
            ex._check_same_module_target_ambiguity(
                s_w8, "crm_contact_update", {"target": "余清安（ID=998535）", "changes": {"mobile": "13520261008"}}, turn={}
            )
        )
        # Allowed when only 1 contact was read
        ex.turn_context.current_request = "联系人还是他 不过手机号换成13520261008了 帮我改一下"
        ex.knowledge.turn_targets = {"/admin-api/crm/contact": {"998535"}}
        self.assertIsNone(
            ex._check_same_module_target_ambiguity(
                s_w8, "crm_contact_update", {"target": "余清安（ID=998535）", "changes": {"mobile": "13520261008"}}, turn={}
            )
        )

    def test_wave2d_fix1_noop_update_form_handoff_refused(self):
        from contextlib import nullcontext
        from web_operation_agent.execution.model_loop_contracts import LoopToolResult
        from web_operation_agent.schemas.common import SCHEMA_VERSIONS
        from web_operation_agent_yudao.executor.slim_loop import YudaoLoopProcedures, YudaoTurnExecutor
        from web_operation_agent_yudao.writes.write_intent import WriteIntent

        scope = "dialog_describedby:el-id-w1-014"
        inst = "dlg-inst-1"
        form_key = (scope, inst)
        obs_ver = SCHEMA_VERSIONS["PageObservation"]
        content_txt = "[Start of page]\n[1]商品编号\n[2]备注\n[3]确 定\n[End of page]"

        def _make_obs(remark_val: str = "标准气动接头 优先发华东仓", code_val: str = "A", epoch: int = 1):
            els = [
                ElementRef(
                    ref="e1",
                    role="textbox",
                    name="商品编号",
                    tag="input",
                    epoch=epoch,
                    attrs={
                        "form_scope": scope,
                        "form_instance": inst,
                        "form_lifetime": inst,
                        "field": "code",
                        "field_label": "商品编号",
                        "value": code_val,
                    },
                ),
                ElementRef(
                    ref="e2",
                    role="textbox",
                    name="备注",
                    tag="textarea",
                    epoch=epoch,
                    attrs={
                        "form_scope": scope,
                        "form_instance": inst,
                        "form_lifetime": inst,
                        "field": "remark",
                        "field_label": "备注",
                        "value": remark_val,
                    },
                ),
                ElementRef(
                    ref="e3",
                    role="button",
                    name="确 定",
                    tag="button",
                    epoch=epoch,
                    attrs={
                        "form_scope": scope,
                        "form_instance": inst,
                        "form_lifetime": inst,
                    },
                ),
            ]
            return PageObservation(
                schema_version=obs_ver,
                epoch=epoch,
                url="http://localhost:40001/wms/md/item",
                title="商品管理",
                landmarks=[],
                elements=els,
                content=content_txt,
                page_route="/wms/md/item",
            )

        def _make_proc_and_session(obs: PageObservation, *, mode: str = "update", changed_keys=(), request: str = "改成标准气动接头 优先发华东仓"):
            dispatched: list[tuple[str, dict]] = []
            pturn: dict = {
                "form_baselines": {form_key: SimpleNamespace(mode=mode)},
                "draft_form_entries": {("dlg", inst, scope, inst, inst)} if mode == "update" else set(),
            }
            if changed_keys:
                pturn["form_changed_keys"] = set(changed_keys)

            class _Proc(YudaoLoopProcedures):
                def __init__(self):
                    self.knowledge = SimpleNamespace(handoffs=(), turn_targets={}, page_path=lambda p: p)
                    self.goal_port = SimpleNamespace(data=None)
                    self.application = SimpleNamespace(descriptor=SimpleNamespace(origin="http://localhost:40001"))
                    self.conventions = ()
                    self.form_fill = None
                    self.turn_context = SimpleNamespace(
                        current_request=request,
                        earlier_requests=(),
                        ordinal_binding=None,
                        write_intent=WriteIntent(mode="save"),
                        executor_turn=pturn,
                        turn_tables=None,
                        explicit_sort=False,
                        prefix_limit=None,
                        actor_reads=None,
                    )
                    self._publish_step_cb = None
                    self._check_fired_cb = None
                    self._check_opening_drops_cb = None
                    self._check_edit_ambiguity_cb = None
                    self._last_action_receipt = None

            proc = _Proc()
            state_box = {"obs": obs}

            def _page_execute(action: str, cmd: dict, navigating: bool = False):
                _ = navigating
                dispatched.append((action, dict(cmd)))
                if action == "fill":
                    ref = cmd.get("ref")
                    new_val = cmd.get("value", "")
                    next_epoch = state_box["obs"].epoch + 1
                    new_els = [
                        ElementRef(
                            ref=e.ref,
                            role=e.role,
                            name=e.name,
                            tag=e.tag,
                            epoch=next_epoch,
                            attrs={**e.attrs, "value": new_val} if e.ref == ref else dict(e.attrs),
                        )
                        for e in state_box["obs"].elements
                    ]
                    state_box["obs"] = PageObservation(
                        schema_version=obs_ver,
                        epoch=next_epoch,
                        url=state_box["obs"].url,
                        title=state_box["obs"].title,
                        landmarks=[],
                        elements=new_els,
                        content=content_txt,
                        page_route=state_box["obs"].page_route,
                    )
                    fake_s.obs = state_box["obs"]
                return SimpleNamespace(
                    state="completed",
                    dispatch="acknowledged",
                    error_code="",
                    receipt=SimpleNamespace(
                        ok=True,
                        action=action,
                        args_echo=cmd,
                        observation=state_box["obs"],
                        command_id="cmd-1",
                        observation_summary=None,
                        fields=(),
                    ),
                )

            fake_s = SimpleNamespace(
                obs=obs,
                terminal_reason="",
                operation=SimpleNamespace(require_live=lambda **_kw: None),
                measure=lambda _k: nullcontext(),
                audit=lambda *_a, **_kw: None,
                progress=lambda *_a, **_kw: None,
                page=SimpleNamespace(
                    checkpoint=lambda: None,
                    execute=_page_execute,
                    handoff=lambda flds, submit: _page_execute("handoff_form", {"fields": flds, "submit": submit}),
                    action_observations=lambda: (),
                ),
            )
            return proc, fake_s, pturn, dispatched

        # 1. Update form where target field already matches -> pre-dispatch refusal, zero commands
        proc1, s1, pturn1, disp1 = _make_proc_and_session(_make_obs("标准气动接头 优先发华东仓"), mode="update")
        r1 = proc1._fill_fields(
            s1,
            [{"label": "备注", "value": "标准气动接头 优先发华东仓"}],
            "",
            {"reads": [], "marked": "", "trace": [], "touched": []},
            then_highlight="确 定",
        )
        self.assertEqual(r1.state, "refused")
        self.assertEqual(r1.dispatch, "not_dispatched")
        self.assertEqual(r1.error_code, "noop_form_already_matches")
        self.assertEqual(disp1, [])
        self.assertIsNone(proc1.form_fill)

        # 2a. Create form with same pre-set value -> allowed (NOT refused as noop)
        proc2a, s2a, _pturn2a, disp2a = _make_proc_and_session(_make_obs("标准气动接头 优先发华东仓"), mode="create")
        r2a = proc2a._fill_fields(
            s2a,
            [{"label": "备注", "value": "标准气动接头 优先发华东仓"}],
            "",
            {"reads": [], "marked": "", "trace": [], "touched": []},
            then_highlight="确 定",
        )
        self.assertNotEqual(r2a.error_code, "noop_form_already_matches")
        self.assertTrue(any(act == "fill" for act, _ in disp2a))

        # 2b. Update form where field actually changed -> allowed
        proc2b, s2b, pturn2b, disp2b = _make_proc_and_session(_make_obs("旧备注"), mode="update")
        r2b = proc2b._fill_fields(
            s2b,
            [{"label": "备注", "value": "标准气动接头 优先发华东仓"}],
            "",
            {"reads": [], "marked": "", "trace": [], "touched": []},
            then_highlight="确 定",
        )
        self.assertNotEqual(r2b.error_code, "noop_form_already_matches")
        self.assertIn(form_key, pturn2b.get("form_changed_keys") or set())
        self.assertTrue(any(act == "fill" for act, _ in disp2b))

        # 3. Two-step update form: prior change on form_changed_keys unlocks later matching field + then_highlight
        proc3, s3, _pturn3, disp3 = _make_proc_and_session(
            _make_obs("标准气动接头 优先发华东仓", code_val="B"),
            mode="update",
            changed_keys={form_key},
        )
        r3 = proc3._fill_fields(
            s3,
            [{"label": "备注", "value": "标准气动接头 优先发华东仓"}],
            "",
            {"reads": [], "marked": "", "trace": [], "touched": []},
            then_highlight="确 定",
        )
        self.assertNotEqual(r3.error_code, "noop_form_already_matches")
        self.assertTrue(any(act in {"fill", "handoff_form"} for act, _ in disp3))

        # 4. Standalone fill_fields (no then_highlight) then standalone highlight on update form -> refused & state cleared
        proc4, s4, pturn4, disp4 = _make_proc_and_session(_make_obs("标准气动接头 优先发华东仓"), mode="update")
        r4_fill = proc4._fill_fields(
            s4,
            [{"label": "备注", "value": "标准气动接头 优先发华东仓"}],
            "",
            {"reads": [], "marked": "", "trace": [], "touched": []},
        )
        self.assertEqual(r4_fill.state, "completed")
        disp4.clear()
        r4_hi = proc4._tool(s4, "highlight", {"index": 3}, {"reads": [], "marked": "", "trace": [], "touched": []})
        self.assertEqual(r4_hi.state, "refused")
        self.assertEqual(r4_hi.dispatch, "not_dispatched")
        self.assertEqual(r4_hi.error_code, "noop_form_already_matches")
        self.assertEqual(disp4, [])
        self.assertIsNone(proc4.form_fill)
        self.assertEqual(pturn4.get("draft_form_entries"), set())

        # 5. Non-recoverable failure classification in YudaoTurnExecutor
        ex = object.__new__(YudaoTurnExecutor)
        self.assertFalse(
            ex._is_recoverable_st_failure(
                "fill_fields",
                LoopToolResult("noop", kind="page", state="refused", error_code="noop_form_already_matches"),
            )
        )

        # 6. Pre-populated form_fill + draft_form_entries cleared by all_noop without blocking later genuine edits
        proc6, s6, pturn6, disp6 = _make_proc_and_session(_make_obs("标准气动接头 优先发华东仓"), mode="update")
        r6_fill = proc6._fill_fields(
            s6,
            [{"label": "备注", "value": "标准气动接头 优先发华东仓"}],
            "",
            {"reads": [], "marked": "", "trace": [], "touched": []},
        )
        self.assertEqual(r6_fill.state, "completed")
        self.assertIsNotNone(proc6.form_fill)
        self.assertTrue(pturn6["draft_form_entries"])
        r6_noop = proc6._fill_fields(
            s6,
            [{"label": "备注", "value": "标准气动接头 优先发华东仓"}],
            "",
            {"reads": [], "marked": "", "trace": [], "touched": []},
            then_highlight="确 定",
        )
        self.assertEqual(r6_noop.error_code, "noop_form_already_matches")
        self.assertIsNone(proc6.form_fill)
        self.assertEqual(pturn6["draft_form_entries"], set())
        self.assertFalse(pturn6.get("submit_handoff_blocked"))

        # Subsequent genuine edit on the SAME form in the same turn still succeeds
        r6_real = proc6._fill_fields(
            s6,
            [{"label": "备注", "value": "新备注内容"}],
            "",
            {"reads": [], "marked": "", "trace": [], "touched": []},
            then_highlight="确 定",
        )
        self.assertNotEqual(r6_real.error_code, "noop_form_already_matches")
        self.assertIn(form_key, pturn6.get("form_changed_keys") or set())

        # 7. Direct _default_handoff after unchanged input() clears form_fill + draft_form_entries without setting turn-wide block
        proc7, s7, pturn7, _disp7 = _make_proc_and_session(_make_obs("标准气动接头 优先发华东仓"), mode="update")
        r7_in = proc7._tool(s7, "input", {"index": 2, "text": "标准气动接头 优先发华东仓"}, {"reads": [], "marked": "", "trace": [], "touched": []})
        self.assertEqual(r7_in.state, "completed")
        proc7.form_fill = {"before": s7.obs, "expected": [(field_identity(s7.obs.elements[1]), "标准气动接头 优先发华东仓")]}
        ex_dh = object.__new__(YudaoTurnExecutor)
        ex_dh.procedures = proc7
        ex_dh._form_key = lambda el: (el.attrs.get("form_scope"), el.attrs.get("form_lifetime") or el.attrs.get("form_instance"))
        ex_dh._ordinal_wrong_row_target = lambda _t: None
        s7.ledger = SimpleNamespace(append=lambda *_a, **_kw: None)
        self.assertEqual(ex_dh._default_handoff(s7, pturn7), "")
        self.assertIsNone(proc7.form_fill)
        self.assertEqual(pturn7["draft_form_entries"], set())
        self.assertFalse(pturn7.get("submit_handoff_blocked"))

        # 7b. Opening dialog inst_2 (create) reusing the SAME form_scope after unchanged inst_1 (update) must NOT be wiped
        inst2 = "dlg-inst-2"
        form_key2 = (scope, inst2)
        obs7b = PageObservation(
            schema_version=obs_ver,
            epoch=1,
            url="http://localhost:40001/wms/md/item",
            title="商品管理",
            landmarks=[],
            elements=[
                ElementRef(
                    ref="e2",
                    role="textbox",
                    name="备注",
                    tag="textarea",
                    epoch=1,
                    attrs={
                        "form_scope": scope,
                        "form_instance": inst2,
                        "form_lifetime": inst2,
                        "field": "remark",
                        "field_label": "备注",
                        "value": "新建值",
                    },
                )
            ],
            content="[Start of page]\n[2]备注\n[End of page]",
            page_route="/wms/md/item",
        )
        proc7b, s7b, pturn7b, _disp7b = _make_proc_and_session(obs7b, mode="create")
        pturn7b["form_baselines"][form_key] = SimpleNamespace(mode="update")
        pturn7b["form_baselines"][form_key2] = SimpleNamespace(mode="create")
        pturn7b["draft_form_entries"] = {("url", "/wms/md/item", scope, "lifetime", inst2)}
        proc7b.form_fill = {"before": obs7b, "expected": [(field_identity(obs7b.elements[0]), "新建值")]}
        ex_dh.procedures = proc7b
        self.assertFalse(ex_dh._prune_noop_update_form_state(s7b, pturn7b))
        self.assertIsNotNone(proc7b.form_fill)
        self.assertEqual(len(pturn7b["draft_form_entries"]), 1)

        # 8. Standalone click mutation on update form (switch or picker_confirm) marks form_changed_keys -> highlight allowed
        obs8_els = list(_make_obs("标准气动接头 优先发华东仓").elements) + [
            ElementRef(
                ref="e4",
                role="switch",
                name="启用",
                tag="button",
                epoch=1,
                attrs={"form_scope": scope, "form_instance": inst, "form_lifetime": inst, "aria-checked": "true"},
            ),
            ElementRef(
                ref="e5",
                role="button",
                name="确 认",
                tag="button",
                epoch=1,
                attrs={"form_scope": "dialog_describedby:picker-sub", "form_instance": "p1", "picker_confirm": "true"},
            ),
        ]
        obs8 = PageObservation(
            schema_version=obs_ver,
            epoch=1,
            url="http://localhost:40001/wms/md/item",
            title="商品管理",
            landmarks=[],
            elements=obs8_els,
            content="[Start of page]\n[1]商品编号\n[2]备注\n[3]确 定\n[4]启用\n[5]确 认\n[End of page]",
            page_route="/wms/md/item",
        )
        proc8, s8, pturn8, disp8 = _make_proc_and_session(obs8, mode="update")
        r8_sw = proc8._tool(s8, "click", {"index": 4}, {"reads": [], "marked": "", "trace": [], "touched": []})
        self.assertEqual(r8_sw.state, "completed")
        self.assertIn(form_key, pturn8.get("form_changed_keys") or set())
        r8_hi = proc8._tool(s8, "highlight", {"index": 3}, {"reads": [], "marked": "", "trace": [], "touched": []})
        self.assertNotEqual(r8_hi.error_code, "noop_form_already_matches")

        proc8b, s8b, pturn8b, _disp8b = _make_proc_and_session(obs8, mode="update")
        r8_pk = proc8b._tool(s8b, "click", {"index": 5}, {"reads": [], "marked": "", "trace": [], "touched": []})
        self.assertEqual(r8_pk.state, "completed")
        self.assertIn(form_key, pturn8b.get("form_changed_keys") or set())

        # 9. Combobox _choice_label & dialog switch already-matching no-op in pre-check
        obs9_els = [
            ElementRef(
                ref="e1",
                role="combobox",
                name="状态",
                tag="div",
                epoch=1,
                attrs={"form_scope": scope, "form_instance": inst, "form_lifetime": inst, "field": "status", "field_label": "状态", "selected_option": "开启"},
            ),
            ElementRef(
                ref="e2",
                role="switch",
                name="默认",
                tag="button",
                epoch=1,
                attrs={"form_scope": scope, "form_instance": inst, "form_lifetime": inst, "field": "defaultStatus", "field_label": "默认", "aria-checked": "true"},
            ),
            ElementRef(
                ref="e3",
                role="button",
                name="确 定",
                tag="button",
                epoch=1,
                attrs={"form_scope": scope, "form_instance": inst, "form_lifetime": inst},
            ),
        ]
        obs9 = PageObservation(
            schema_version=obs_ver,
            epoch=1,
            url="http://localhost:40001/wms/md/item",
            title="商品管理",
            landmarks=[],
            elements=obs9_els,
            content="[Start of page]\n[1]状态\n[2]默认\n[3]确 定\n[End of page]",
            page_route="/wms/md/item",
        )
        proc9, s9, _pturn9, disp9 = _make_proc_and_session(obs9, mode="update")
        proc9.goal_port = SimpleNamespace(
            data=SimpleNamespace(choice_label=lambda _u, _f, val: "开启" if val == "0" else val)
        )
        r9 = proc9._fill_fields(
            s9,
            [{"label": "状态", "value": "0"}, {"label": "默认", "value": "开启"}],
            "",
            {"reads": [], "marked": "", "trace": [], "touched": []},
            then_highlight="确 定",
        )
        self.assertEqual(r9.error_code, "noop_form_already_matches")
        self.assertEqual(disp9, [])

    def test_wave2d_fix2_non_convention_hub_homonym_banner_and_option_ranking(self):
        from web_operation_agent_yudao.executor.page_module_context import prioritize_find_record_hits

        hub_obs = SimpleNamespace(page_route="/index", url="http://localhost:40001/index", elements=())
        hits = [
            ("crm/customer", (("998327", "杭州知澄锦程工业技术有限公司", "/crm/customer/detail/998327"),)),
            ("erp/customer", (("998191", "杭州知澄锦程工业技术有限公司", ""),)),
            ("mes/md-client", (("115", "杭州知澄锦程工业技术有限公司", ""),)),
            ("crm/clue", (("117", "杭州知澄锦程工业技术有限公司", "/crm/clue/detail/117"),)),
            ("erp/supplier", (("998163", "杭州知澄锦程工业技术有限公司", ""),)),
            ("mes/md-vendor", (("115", "杭州知澄锦程工业技术有限公司", ""),)),
        ]
        labels = {
            "crm/customer": "CRM 客户",
            "erp/customer": "ERP 客户",
            "mes/md-client": "MES 客户",
            "crm/clue": "线索",
            "erp/supplier": "ERP 供应商",
            "mes/md-vendor": "MES 供应商",
        }
        # 1. Bare company name (non-convention word): banner drops default-convention shortcut; ERP 供应商 enters top 4
        _ord1, prim1, banner1, opts1 = prioritize_find_record_hits(
            hits,
            name="杭州知澄锦程工业技术有限公司",
            obs_or_route=hub_obs,
            prompt="先帮我看看杭州知澄锦程工业技术有限公司现在的联系人和电话是谁",
            labels=labels,
        )
        self.assertEqual(prim1, [])
        self.assertIn("跨模块同名提示", banner1)
        self.assertIn("非默认约定词", banner1)
        self.assertNotIn("组织默认约定", banner1)
        self.assertEqual(len(opts1), 4)
        opt_labels1 = [o["label"] for o in opts1]
        self.assertTrue(any("ERP 供应商" in lbl for lbl in opt_labels1))
        self.assertFalse(any("线索" in lbl for lbl in opt_labels1))

        # 2. Explicit convention word ("客户"): preserves convention wording in banner
        _ord2, _prim2, banner2, opts2 = prioritize_find_record_hits(
            hits,
            name="杭州知澄锦程工业技术有限公司",
            obs_or_route=hub_obs,
            prompt="先帮我看看杭州知澄锦程工业技术有限公司这个客户的联系人",
            labels=labels,
        )
        self.assertIn("组织默认约定", banner2)
        self.assertEqual(len(opts2), 4)

    def test_wave2e_fix1_post_sql_omitted_requested_column_warning(self):
        from web_operation_agent_yudao.executor.slim_loop import YudaoLoopProcedures

        class _Proc(YudaoLoopProcedures):
            def __init__(self, current_request: str):
                self.turn_context = SimpleNamespace(
                    current_request=current_request,
                    earlier_requests=(),
                )

        proc = _Proc("先帮我看看杭州知澄锦程工业技术有限公司现在的联系人和电话是谁")
        store = SimpleNamespace(
            tables={
                "t3": {
                    "path": "erp/supplier/page",
                    "column_labels": {
                        "id": "供应商编号",
                        "name": "名称",
                        "contact": "联系人",
                        "mobile": "手机号码",
                        "telephone": "联系电话",
                    },
                }
            },
            table_rows={
                "t3": [
                    {
                        "id": 998163,
                        "name": "杭州知澄锦程工业技术有限公司",
                        "contact": "褚安轩",
                        "mobile": "13590000114",
                    }
                ]
            },
        )
        # 1. SQL omits non-empty requested column "contact" ("联系人") -> emits warning
        note_miss = proc._post_sql_guard_notes(
            store,
            "SELECT name, mobile, telephone FROM t3",
            {"table_ref": "q1"},
            policy_turn={},
        )
        self.assertIn("【漏列提示】", note_miss)
        self.assertIn("t3", note_miss)
        self.assertIn("contact", note_miss)
        self.assertIn("联系人", note_miss)

        # 2. SQL selects `contact` -> empty note
        note_ok = proc._post_sql_guard_notes(
            store,
            "SELECT name, contact, mobile, telephone FROM t3",
            {"table_ref": "q2"},
            policy_turn={},
        )
        self.assertEqual(note_ok, "")

        # 3. `contact` empty across all rows -> empty note
        store_empty = SimpleNamespace(
            tables=store.tables,
            table_rows={"t3": [{"id": 998163, "name": "杭州知澄锦程工业技术有限公司", "contact": None, "mobile": "13590000114"}]},
        )
        self.assertEqual(
            proc._post_sql_guard_notes(store_empty, "SELECT name, mobile FROM t3", {"table_ref": "q3"}, policy_turn={}),
            "",
        )

        # 4. `SELECT * FROM t3` -> empty note
        self.assertEqual(
            proc._post_sql_guard_notes(store, "SELECT * FROM t3", {"table_ref": "q4"}, policy_turn={}),
            "",
        )

        # 5. Prompt does not ask for "联系人" -> empty note
        proc_phone = _Proc("查一下这家供应商的手机号")
        self.assertEqual(
            proc_phone._post_sql_guard_notes(store, "SELECT name, mobile FROM t3", {"table_ref": "q5"}, policy_turn={}),
            "",
        )

    def test_wave2e_fix2_session_multi_read_guard_and_uncertain_refusal(self):
        from collections import OrderedDict
        from web_operation_agent.execution.model_loop_contracts import LoopToolResult
        from web_operation_agent_yudao.executor.slim_loop import YudaoTurnExecutor

        ex = object.__new__(YudaoTurnExecutor)
        ex._verified_creates = OrderedDict()
        ex._session_read_targets = OrderedDict()
        ex._earlier_words = ("先帮我看看杭州知澄锦程工业技术有限公司现在的联系人和电话是谁",)
        ex.channel = SimpleNamespace(session_id="sess-w2e-1")
        ex.conversation_state = SimpleNamespace(conversation_id="sess-w2e-1", model_context=lambda: {"prior_turns": [{"user": "u1"}]})
        ex.goal_port = SimpleNamespace(data=None)

        s = SimpleNamespace(
            obs=SimpleNamespace(page_route="/index", url="http://localhost:40001/index", elements=()),
            message=SimpleNamespace(text="联系人还是他 不过手机号换成13520261008了 帮我改一下"),
        )
        # 1. Record scoped 2-row read; ignore 1-row and 25-row broad reads
        tables_t1 = SimpleNamespace(
            tables={
                "t1": {"path": "/admin-api/crm/contact/page-by-customer", "total": 2, "complete": True},
                "t2": {"path": "/admin-api/erp/supplier/page", "total": 1, "complete": True},
                "t3": {"path": "/admin-api/crm/contact/page", "total": 100, "complete": False},
            },
            table_rows={
                "t1": [{"id": 998535, "name": "余清安"}, {"id": 998536, "name": "邵若文"}],
                "t2": [{"id": 998163, "name": "杭州知澄锦程工业技术有限公司"}],
                "t3": [{"id": i, "name": f"C{i}"} for i in range(1, 26)],
            },
        )
        ex._record_session_read_targets(s, tables_t1)
        bucket = ex._session_read_targets_store()["sess-w2e-1"]
        self.assertEqual(list(bucket.keys()), ["crm/contact"])
        self.assertEqual(dict(bucket["crm/contact"]), {"998535": "余清安", "998536": "邵若文"})

        # 2. Turn 2 re-queries only "余清安" (turn_targets has 1 id), pronoun "他" still blocked with needs_input
        ex.knowledge = SimpleNamespace(turn_targets={"/admin-api/crm/contact": {"998535"}})
        ex.turn_context = SimpleNamespace(
            current_request="联系人还是他 不过手机号换成13520261008了 帮我改一下",
            earlier_requests=("先帮我看看杭州知澄锦程工业技术有限公司现在的联系人和电话是谁",),
            ordinal_binding=None,
            turn_tables=None,
        )
        blocked = ex._check_same_module_target_ambiguity(
            s, "crm_contact_update", {"target": "余清安（ID=998535）", "changes": {"mobile": "13520261008"}}, turn={}
        )
        self.assertIsNotNone(blocked)
        self.assertEqual(blocked.state, "needs_input")
        self.assertEqual(blocked.error_code, "ambiguous_same_module_target")
        self.assertGreaterEqual(len(blocked.input_options), 2)

        # 3. Turn 3 uncertain reply refuses instead of re-asking indefinitely; non-recoverable
        ex.turn_context.current_request = "这个我不清楚"
        s_uncertain = SimpleNamespace(obs=s.obs, message=SimpleNamespace(text="这个我不清楚"))
        refused = ex._check_same_module_target_ambiguity(
            s_uncertain, "crm_contact_update", {"target": "余清安（ID=998535）", "changes": {"mobile": "13520261008"}}, turn={}
        )
        self.assertIsNotNone(refused)
        self.assertEqual(refused.state, "refused")
        self.assertEqual(refused.error_code, "unresolved_target_ambiguity")
        self.assertFalse(
            ex._is_recoverable_st_failure(
                "propose_operation",
                LoopToolResult("refused", kind="write", state="refused", error_code="unresolved_target_ambiguity"),
            )
        )

        # 4. Explicit name or ID -> allowed
        ex.turn_context.current_request = "把余清安手机号换成13520261008"
        self.assertIsNone(
            ex._check_same_module_target_ambiguity(
                s, "crm_contact_update", {"target": "余清安（ID=998535）", "changes": {"mobile": "13520261008"}}, turn={}
            )
        )
        ex.turn_context.current_request = "把 998535 手机号换成13520261008"
        self.assertIsNone(
            ex._check_same_module_target_ambiguity(
                s, "crm_contact_update", {"target": "余清安（ID=998535）", "changes": {"mobile": "13520261008"}}, turn={}
            )
        )

        # 5. Fresh session clears _session_read_targets_store
        ex._sync_verified_creates_for_session("sess-w2e-1", prior_turns=[])
        self.assertNotIn("sess-w2e-1", ex._session_read_targets_store())

        # 6. _check_hub_write_ambiguity resolves unmentioned bare numeric ID via turn_tables
        ex.goal_port = SimpleNamespace(
            data=SimpleNamespace(
                _entities={
                    "erp/supplier": SimpleNamespace(label="ERP 供应商"),
                    "mes/md/vendor": SimpleNamespace(label="MES 供应商"),
                },
                find=lambda ent, nm, limit=6: [SimpleNamespace(id="115", name="杭州知澄锦程工业技术有限公司")]
                if ent == "mes/md/vendor" and nm == "杭州知澄锦程工业技术有限公司"
                else [],
            )
        )
        ex.turn_context = SimpleNamespace(
            current_request="把这家供应商的手机号改一下",
            earlier_requests=(),
            ordinal_binding=None,
            turn_tables=(
                SimpleNamespace(
                    tables={"t3": {"path": "/admin-api/erp/supplier/page"}},
                    table_rows={"t3": [{"id": 998163, "name": "杭州知澄锦程工业技术有限公司"}]},
                ),
                "2026-10-25",
                "Asia/Shanghai",
            ),
        )
        s_hub = SimpleNamespace(obs=s.obs, message=SimpleNamespace(text="把这家供应商的手机号改一下"))
        hub_amb = ex._check_hub_write_ambiguity(
            s_hub, "erp_supplier_update", {"target": "998163", "changes": {"mobile": "13520261008"}}, turn={}
        )
        self.assertIsNotNone(hub_amb)
        self.assertEqual(hub_amb.error_code, "cross_module_ambiguous")

        # Mentioned explicit numeric ID -> does NOT substitute name
        ex.turn_context.current_request = "把编号 998163 的手机号改一下"
        self.assertIsNone(
            ex._check_hub_write_ambiguity(
                s_hub, "erp_supplier_update", {"target": "998163", "changes": {"mobile": "13520261008"}}, turn={}
            )
        )


if __name__ == "__main__":
    unittest.main()
