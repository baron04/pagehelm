"""Unit tests for Yudao convention writes, ERP line totals, and disabled-field idempotency."""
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


def _ctx(actor_id: str = "9") -> OperationContext:
    now = int(time.time() * 1000)
    actor = PrincipalContext(
        1, "yudao", "1", "7", actor_id, "synthetic",
        now - 1000, now + 60000, ("yudao.read", "yudao.write"),
    )
    return OperationContext.create(actor, session_id="s", turn_id="t", operation_id="o", deadline_ms=now + 30000)


def _synthetic_openapi() -> dict:
    return {
        "paths": {
            "/admin-api/promotion/coupon-template/page": {
                "get": {
                    "tags": ["管理后台 - 优惠券模板"],
                    "parameters": [
                        {"name": "name", "in": "query", "schema": {"type": "string"}},
                        {"name": "pageNo", "in": "query", "schema": {"type": "integer"}},
                        {"name": "pageSize", "in": "query", "schema": {"type": "integer"}},
                    ],
                    "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CouponPage"}}}}},
                }
            },
            "/admin-api/promotion/coupon-template/get": {
                "get": {
                    "tags": ["管理后台 - 优惠券模板"],
                    "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CouponGet"}}}}},
                }
            },
            "/admin-api/promotion/coupon-template/update": {
                "put": {
                    "tags": ["管理后台 - 优惠券模板"],
                    "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/CouponUpdateReq"}}}},
                    "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultBoolean"}}}}},
                }
            },
            "/admin-api/promotion/coupon-template/update-status": {
                "put": {
                    "tags": ["管理后台 - 优惠券模板"],
                    "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/StatusReq"}}}},
                    "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultBoolean"}}}}},
                }
            },
            "/admin-api/hrm/employee/page": {
                "get": {
                    "tags": ["管理后台 - 员工档案"],
                    "parameters": [
                        {"name": "name", "in": "query", "schema": {"type": "string"}},
                        {"name": "pageNo", "in": "query", "schema": {"type": "integer"}},
                        {"name": "pageSize", "in": "query", "schema": {"type": "integer"}},
                    ],
                    "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/EmpPage"}}}}},
                }
            },
            "/admin-api/hrm/employee/get": {
                "get": {
                    "tags": ["管理后台 - 员工档案"],
                    "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/EmpGet"}}}}},
                }
            },
            "/admin-api/hrm/employee/update": {
                "put": {
                    "tags": ["管理后台 - 员工档案"],
                    "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/EmpUpdateReq"}}}},
                    "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultBoolean"}}}}},
                }
            },
            "/admin-api/hrm/salary/employee-info/get": {
                "get": {
                    "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/EmpGet"}}}}},
                }
            },
            "/admin-api/hrm/salary/employee-info/update": {
                "put": {
                    "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/EmpUpdateReq"}}}},
                    "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultLong"}}}}},
                }
            },
            "/admin-api/erp/purchase-in/get": {
                "get": {
                    "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/ErpGet"}}}}},
                }
            },
            "/admin-api/erp/purchase-in/update": {
                "put": {
                    "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/ErpUpdateReq"}}}},
                    "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultBoolean"}}}}},
                }
            },
            "/admin-api/product/spu/page": {
                "get": {
                    "tags": ["管理后台 - 商品 SPU"],
                    "parameters": [
                        {"name": "name", "in": "query", "schema": {"type": "string"}},
                        {"name": "pageNo", "in": "query", "schema": {"type": "integer"}},
                        {"name": "pageSize", "in": "query", "schema": {"type": "integer"}},
                    ],
                    "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/SpuPage"}}}}},
                }
            },
            "/admin-api/product/spu/get-detail": {
                "get": {
                    "tags": ["管理后台 - 商品 SPU"],
                    "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/SpuGet"}}}}},
                }
            },
            "/admin-api/product/spu/update-status": {
                "put": {
                    "tags": ["管理后台 - 商品 SPU"],
                    "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/StatusReq"}}}},
                    "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultBoolean"}}}}},
                }
            },
        },
        "components": {
            "schemas": {
                "CommonResultBoolean": {"type": "object", "properties": {"code": {"type": "integer"}, "data": {"type": "boolean"}}},
                "CommonResultLong": {"type": "object", "properties": {"code": {"type": "integer"}, "data": {"type": "integer"}}},
                "StatusReq": {"type": "object", "required": ["id", "status"], "properties": {"id": {"type": "integer"}, "status": {"type": "integer"}}},
                "CouponUpdateReq": {
                    "type": "object",
                    "required": ["id", "name", "usePrice"],
                    "properties": {
                        "id": {"type": "integer"},
                        "name": {"type": "string", "description": "优惠券名称"},
                        "usePrice": {"type": "integer", "description": "满多少金额可用"},
                        "discountPrice": {"type": "integer", "description": "优惠金额"},
                        "discountPercent": {"type": "integer", "description": "折扣百分比"},
                        "description": {"type": "string", "description": "使用说明"},
                        "apiSecret": {"type": "string", "description": "通道密钥"},
                    },
                },
                "CouponResp": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "integer"},
                        "name": {"type": "string"},
                        "usePrice": {"type": "integer"},
                        "discountPrice": {"type": "integer"},
                        "discountPercent": {"type": "integer"},
                        "description": {"type": "string"},
                        "status": {"type": "integer"},
                    },
                },
                "CouponGet": {"type": "object", "properties": {"data": {"$ref": "#/components/schemas/CouponResp"}}},
                "CouponPage": {"type": "object", "properties": {"data": {"type": "object"}}},
                "EmpUpdateReq": {
                    "type": "object",
                    "required": ["id", "name", "mobile"],
                    "properties": {
                        "id": {"type": "integer"},
                        "name": {"type": "string", "description": "员工姓名"},
                        "mobile": {"type": "string", "description": "手机号"},
                        "deptId": {"type": "integer", "description": "部门编号"},
                        "status": {"type": "integer", "description": "员工状态"},
                        "entryTime": {"type": "string", "format": "date-time", "description": "入职时间"},
                        "remark": {"type": "string", "description": "备注"},
                    },
                },
                "EmpResp": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "integer"},
                        "name": {"type": "string"},
                        "mobile": {"type": "string"},
                        "deptId": {"type": "integer"},
                        "status": {"type": "integer"},
                        "entryTime": {"type": "integer"},
                        "remark": {"type": "string"},
                    },
                },
                "EmpGet": {"type": "object", "properties": {"data": {"$ref": "#/components/schemas/EmpResp"}}},
                "EmpPage": {"type": "object", "properties": {"data": {"type": "object"}}},
                "LineItem": {"type": "object", "properties": {"productId": {"type": "integer"}}},
                "ErpUpdateReq": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "integer"},
                        "items": {"type": "array", "items": {"$ref": "#/components/schemas/LineItem"}},
                    },
                },
                "ErpGet": {"type": "object", "properties": {"data": {"$ref": "#/components/schemas/ErpUpdateReq"}}},
                "SpuResp": {"type": "object", "properties": {"id": {"type": "integer"}, "name": {"type": "string"}, "status": {"type": "integer"}}},
                "SpuGet": {"type": "object", "properties": {"data": {"$ref": "#/components/schemas/SpuResp"}}},
                "SpuPage": {"type": "object", "properties": {"data": {"type": "object"}}},
            }
        },
    }


def _write_synthetic_release(root: Path) -> YudaoSource:
    (root / "server" / "yudao-module-hrm" / "src" / "main" / "java").mkdir(parents=True)
    (root / "ui" / "src" / "utils").mkdir(parents=True)
    (root / "ui" / "src" / "api" / "mall" / "promotion" / "coupon").mkdir(parents=True)
    (root / "ui" / "src" / "api" / "hrm").mkdir(parents=True)
    (root / "ui" / "src" / "views" / "mall" / "promotion" / "coupon").mkdir(parents=True)
    (root / "ui" / "src" / "views" / "hrm").mkdir(parents=True)

    (root / "ui" / "src" / "utils" / "dict.ts").write_text(
        "export enum DICT_TYPE {\n  HRM_EMPLOYEE_STATUS = 'hrm_employee_status',\n}\n",
        encoding="utf-8",
    )
    (root / "ui" / "src" / "api" / "mall" / "promotion" / "coupon" / "couponTemplate.ts").write_text(
        "export function updateCouponTemplate(data: any) {\n"
        "  return request.put({ url: '/promotion/coupon-template/update', data })\n"
        "}\n",
        encoding="utf-8",
    )
    (root / "ui" / "src" / "views" / "mall" / "promotion" / "coupon" / "CouponTemplateForm.vue").write_text(
        "<template><el-form :model=\"formData\">"
        "<el-form-item label=\"使用门槛\" prop=\"usePrice\"><el-input v-model=\"formData.usePrice\" /></el-form-item>"
        "<el-form-item label=\"优惠金额\" prop=\"discountPrice\"><el-input v-model=\"formData.discountPrice\" /></el-form-item>"
        "<el-form-item label=\"折扣\" prop=\"discountPercent\"><el-input v-model=\"formData.discountPercent\" /></el-form-item>"
        "</el-form></template>\n<script setup lang=\"ts\">\n"
        "import * as CouponTemplateApi from '@/api/mall/promotion/coupon/couponTemplate'\n"
        "const open = async (id: number) => {\n"
        "  const data = await CouponTemplateApi.getCouponTemplate(id)\n"
        "  formData.value = { ...data, discountPercent: data.discountPercent / 10.0 }\n"
        "}\n"
        "const submit = async () => {\n"
        "  const data = {\n"
        "    ...formData.value,\n"
        "    usePrice: convertToInteger(formData.value.usePrice),\n"
        "    discountPrice: convertToInteger(formData.value.discountPrice),\n"
        "    discountPercent: formData.value.discountPercent * 10,\n"
        "  }\n"
        "  await CouponTemplateApi.updateCouponTemplate(data)\n"
        "}\n</script>\n",
        encoding="utf-8",
    )
    (root / "ui" / "src" / "api" / "hrm" / "employee.ts").write_text(
        "export const updateEmployee = (data: any) => {\n"
        "  return request.put({ url: '/hrm/employee/update', data })\n"
        "}\n",
        encoding="utf-8",
    )
    (root / "ui" / "src" / "views" / "hrm" / "EmployeeForm.vue").write_text(
        "<template><el-form :model=\"formData\">"
        "<el-form-item label=\"员工状态\" prop=\"status\">"
        "<el-select v-model=\"formData.status\">"
        "<el-option v-for=\"d in getIntDictOptions(DICT_TYPE.HRM_EMPLOYEE_STATUS)\" :label=\"d.label\" :value=\"d.value\" />"
        "</el-select></el-form-item></el-form></template>\n<script setup lang=\"ts\">\n"
        "import * as EmployeeApi from '@/api/hrm/employee'\n"
        "const submit = async () => { await EmployeeApi.updateEmployee(formData.value) }\n"
        "</script>\n",
        encoding="utf-8",
    )
    return YudaoSource(root, release="v-synth")


class FakeYudaoClient:
    tenant = "1"

    def __init__(self):
        self.records = {
            ("promotion/coupon-template", 7): {
                "id": 7,
                "name": "合成满减券",
                "usePrice": 10000,
                "discountPrice": 1500,
                "discountPercent": None,
                "description": "原说明",
                "status": 0,
            },
            ("hrm/employee", 11): {
                "id": 11,
                "name": "周敏",
                "mobile": "13800000011",
                "deptId": 101,
                "status": 2,
                "entryTime": 1767225600000,
                "remark": "首批",
            },
            ("product/spu", 50): {
                "id": 50,
                "name": "合成台灯",
                "status": 1,
                "price": 9900,
            },
            ("product/spu", 51): {
                "id": 51,
                "name": "回收站商品",
                "status": -1,
                "price": 1000,
            },
        }
        self.writes: list[tuple] = []

    def get(self, path: str, **params):
        if path == "system/auth/get-permission-info":
            return {"user": {"id": 9, "nickname": "管理员"}, "roles": ["super_admin"]}
        if path == "system/dict-data/simple-list":
            return [
                {"dictType": "hrm_employee_status", "label": "正式", "value": "1"},
                {"dictType": "hrm_employee_status", "label": "试用", "value": "2"},
            ]
        if path == "system/dept/simple-list":
            return [
                {"id": 100, "name": "总公司", "parentId": 0},
                {"id": 101, "name": "人事部", "parentId": 100},
                {"id": 102, "name": "研发中心", "parentId": 100},
            ]
        if path.endswith("/page"):
            entity = path[:-len("/page")]
            name_q = (params.get("name") or "").strip().casefold()
            rows = [
                copy.deepcopy(r)
                for (ent, _), r in self.records.items()
                if ent == entity and (not name_q or name_q in str(r.get("name") or "").casefold())
            ]
            return {"total": len(rows), "list": rows}
        if path == "product/spu/get-detail":
            return copy.deepcopy(self.records.get(("product/spu", int(params["id"]))))
        if path.endswith("/get"):
            return copy.deepcopy(self.records.get((path[:-len("/get")], int(params["id"]))))
        raise AssertionError(f"unexpected GET {path} {params}")

    def write_once(self, method: str, path: str, *, body: dict, params=None, operation: str = ""):
        self.writes.append((method, path, copy.deepcopy(body), params, operation))
        if path.endswith("/update"):
            ent = path[:-len("/update")]
            self.records[(ent, body["id"])].update(body)
            return True
        if path.endswith("/update-status"):
            ent = path[:-len("/update-status")]
            rid = body["id"] if body else params["id"]
            st = body["status"] if body else params["status"]
            self.records[(ent, rid)]["status"] = st
            return True
        raise AssertionError(f"unexpected write {method} {path}")


class FakeGoalData:
    def __init__(self, docs: dict, source=None):
        self._documents = docs
        self._source = source
        self.invalidated: list[frozenset[str]] = []

    def time_zone(self) -> str:
        return "Asia/Shanghai"

    def find(self, entity: str, name: str, *, limit: int = 8):
        return ()

    def invalidate_reads(self, entities: frozenset[str]) -> None:
        self.invalidated.append(entities)



class ConventionWriteTestCase(unittest.TestCase):

    def setUp(self) -> None:
        from unittest.mock import patch

        p1 = patch("web_operation_agent_yudao.writes.convention_catalog._prune_clean_flat_catalog", side_effect=lambda cat: cat)
        p2 = patch("web_operation_agent_yudao.writes.convention_writes._prune_clean_flat_catalog", side_effect=lambda cat: cat)
        p1.start()
        p2.start()
        self.addCleanup(p1.stop)
        self.addCleanup(p2.stop)
