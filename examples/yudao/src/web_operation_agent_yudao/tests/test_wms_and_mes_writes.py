"""Unit tests for T8.5 WMS order operations, WMS vs ERP disambiguation, and MES auto-code writes."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
import re
import tempfile
from types import SimpleNamespace
import unittest
from zoneinfo import ZoneInfo

from web_operation_agent.business.compiled_create_handler import CompiledCreateHandler
from web_operation_agent.business.compiled_write_specs import CompiledCreateSpec, CompiledFieldDefault
from web_operation_agent.business.convention_write_specs import ConventionFieldSpec
from web_operation_agent.business.errors import BusinessMutationRefusedError, BusinessToolReferenceError
from web_operation_agent_yudao.executor.domain_toolpacks import search_write_directory
from web_operation_agent_yudao.executor.page_module_context import resolve_effective_module
from web_operation_agent_yudao.reads.bound_data_reads import turn_actor_reads
from web_operation_agent_yudao.rules.compiled_write_java_analysis import _compile_vue_create_defaults
from web_operation_agent_yudao.writes.convention_writes import YudaoConventionWritePort
from web_operation_agent_yudao.writes.write_domain_ops import domain_op_tools
from web_operation_agent_yudao.writes.write_inputs import generate_mes_auto_code
from web_operation_agent_yudao.writes.write_status_ops import status_tools


class _StubBase:
    def __init__(self, actor_id: int = 1):
        self.actor_id = actor_id

    def _actor(self, _context):
        return {"id": self.actor_id, "nickname": "测试账号"}


class _FakeWmsMesClient:
    def __init__(self):
        self.read_generation = 0
        self.writes: list[tuple[str, str, dict | None, dict | None]] = []
        self.receipts: dict[int, dict] = {
            11: {"id": 11, "no": "RK202610220001", "status": 0, "warehouseId": 1, "type": 101},
        }
        self.shipments: dict[int, dict] = {
            5: {
                "id": 5, "no": "CK202610220005", "status": 0, "warehouseId": 1, "type": 201,
                "details": [{"skuId": 201, "quantity": 5}],
            },
            6: {"id": 6, "no": "CK202610220006", "status": 4, "warehouseId": 1, "type": 201},
            7: {
                "id": 7, "no": "CK202610220007", "status": 0, "warehouseId": 1, "type": 201,
                "details": [{"skuId": 201, "quantity": 6}, {"skuId": 201, "quantity": 6}],
            },
        }
        self.work_orders: dict[int, dict] = {}
        self.repairs: dict[int, dict] = {}
        self.next_id = 100
        self.inventory = [
            {"id": 1, "warehouseId": 1, "skuId": 201, "quantity": 10},
            {"id": 2, "warehouseId": 1, "skuId": 202, "quantity": 2},
        ]

    def get(self, path: str, **params):
        if path == "wms/warehouse/simple-list":
            return [{"id": 1, "name": "华东周转仓", "code": "WH-HD"}]
        if path == "wms/merchant/page":
            rows = [
                {"id": 31, "name": "观澜景信物流设备有限责任公司", "type": 2, "code": "M-SUP"},
                {"id": 32, "name": "北辰益诚电力技术有限责任公司", "type": 1, "code": "M-CUS"},
            ]
            name = params.get("name")
            if name:
                rows = [r for r in rows if name in r["name"]]
            return {"list": rows, "total": len(rows)}
        if path == "wms/item/page":
            rows = [
                {"id": 101, "name": "清越轴流散热风扇 16×30 mm / 24V", "code": "IT-FAN"},
                {"id": 102, "name": "澜庭直线导轨 HG10-25", "code": "IT-RAIL"},
            ]
            name = params.get("name")
            if name:
                rows = [r for r in rows if name in r["name"]]
            return {"list": rows, "total": len(rows)}
        if path == "wms/item/get":
            if params.get("id") == 101:
                return {
                    "id": 101,
                    "name": "清越轴流散热风扇 16×30 mm / 24V",
                    "skus": [
                        {"id": 201, "itemId": 101, "name": "标准版 / 10 型", "code": "SKU-10"},
                        {"id": 203, "itemId": 101, "name": "加厚版 / 20 型", "code": "SKU-20"},
                    ],
                }
            if params.get("id") == 102:
                return {
                    "id": 102,
                    "name": "澜庭直线导轨 HG10-25",
                    "skus": [
                        {"id": 202, "itemId": 102, "name": "标准规格", "code": "SKU-RAIL"},
                    ],
                }
        if path == "wms/inventory/list":
            wh_id = params.get("warehouseId")
            return [r for r in self.inventory if r["warehouseId"] == wh_id]
        if path == "wms/receipt-order/page":
            rows = list(self.receipts.values())
            if params.get("no"):
                rows = [r for r in rows if r["no"] == params["no"]]
            return {"list": rows, "total": len(rows)}
        if path == "wms/receipt-order/get":
            return self.receipts.get(int(params["id"]))
        if path == "wms/shipment-order/page":
            rows = list(self.shipments.values())
            if params.get("no"):
                rows = [r for r in rows if r["no"] == params["no"]]
            return {"list": rows, "total": len(rows)}
        if path == "wms/shipment-order/get":
            return self.shipments.get(int(params["id"]))
        if path == "mes/md/item/page":
            rows = [{"id": 501, "name": "朔方工业以太网网关 GW-616", "code": "GW-616"}]
            name = params.get("name")
            if name:
                rows = [r for r in rows if name in r["name"]]
            return {"list": rows, "total": len(rows)}
        if path == "mes/pro/work-order/page":
            rows = list(self.work_orders.values())
            if params.get("code"):
                rows = [r for r in rows if r.get("code") == params["code"]]
            return {"list": rows, "total": len(rows)}
        if path == "mes/pro/work-order/get":
            return self.work_orders.get(int(params["id"]))
        if path == "mes/dv/machinery/page":
            return {"list": [{"id": 5, "name": "数控车床", "code": "MC-005"}], "total": 1}
        if path == "mes/dv/repair/page":
            rows = list(self.repairs.values())
            if params.get("code"):
                rows = [r for r in rows if r.get("code") == params["code"]]
            return {"list": rows, "total": len(rows)}
        if path == "mes/dv/repair/get":
            return self.repairs.get(int(params["id"]))
        if path == "system/auth/get-permission-info":
            return {"user": {"id": 1, "nickname": "测试账号"}}
        return {"list": [], "total": 0}

    def write_once(self, method: str, path: str, *, body=None, params=None, operation: str = ""):
        del operation
        self.writes.append((method, path, body, params))
        if path == "wms/shipment-order/complete":
            rid = int(params["id"])
            self.shipments[rid]["status"] = 4
            return True
        if path == "wms/receipt-order/complete":
            rid = int(params["id"])
            self.receipts[rid]["status"] = 4
            return True
        if path == "wms/receipt-order/create":
            self.next_id += 1
            rec = {"id": self.next_id, "status": 0, **dict(body)}
            self.receipts[self.next_id] = rec
            return self.next_id
        if path == "wms/shipment-order/create":
            self.next_id += 1
            rec = {"id": self.next_id, "status": 0, **dict(body)}
            self.shipments[self.next_id] = rec
            return self.next_id
        if path == "mes/md/auto-code-record/generate":
            rule = body["ruleCode"]
            return f"AUTO-{rule}-0001"
        if path == "mes/pro/work-order/create":
            self.next_id += 1
            rec = {"id": self.next_id, "status": 0, **dict(body)}
            self.work_orders[self.next_id] = rec
            return self.next_id
        if path == "mes/dv/repair/create":
            self.next_id += 1
            rec = {"id": self.next_id, "status": 0, **dict(body)}
            self.repairs[self.next_id] = rec
            return self.next_id
        return True


class _StubGoalData:
    def __init__(self):
        self.invalidated: list[frozenset[str]] = []
        self._documents = {
            "paths": {
                "/admin-api/mes/dv/machinery/page": {"get": {}},
                "/admin-api/mes/dv/machinery/get": {"get": {}},
            }
        }

    def invalidate_reads(self, entities: frozenset[str]):
        self.invalidated.append(entities)


class WmsAndMesWriteTests(unittest.TestCase):
    def _domain_handler(self, client, op_name: str):
        tools = {
            t.name: t.handler
            for t in domain_op_tools(client, _StubGoalData(), lambda *_: _StubBase())
        }
        return tools[op_name]

    def _status_handler(self, client, op_name: str):
        tools = {
            t.name: t.handler
            for t in status_tools(client, _StubGoalData(), lambda *_: _StubBase())
        }
        return tools[op_name]

    def test_wms_receipt_order_create_resolves_sku_spec_and_verifies_readback(self):
        client = _FakeWmsMesClient()
        handler = self._domain_handler(client, "wms_receipt_order_create")
        spec = handler.prepare({
            "type": "采购入库",
            "warehouse": "华东周转仓",
            "merchant": "观澜景信物流设备有限责任公司",
            "remark": "十月下旬补货入库",
            "details": [{
                "item": "清越轴流散热风扇 16×30 mm / 24V",
                "spec": "标准版 / 10 型",
                "quantity": 25,
                "price": 188,
            }],
        })
        self.assertEqual(client.writes, [])
        body = spec.args["body"]
        self.assertEqual(body["type"], 101)
        self.assertEqual(body["warehouseId"], 1)
        self.assertEqual(body["merchantId"], 31)
        self.assertTrue(body["no"].startswith("RK"))
        self.assertEqual(body["details"][0]["skuId"], 201)
        self.assertEqual(body["details"][0]["totalPrice"], 4700.0)

        res = handler.dispatch(spec.args)
        self.assertTrue(res.content["verified"])
        self.assertEqual(res.content["entity"], "wms/receipt-order")

        # Ambiguous multi-SKU item without spec raises reference error with choices.
        with self.assertRaises(BusinessToolReferenceError) as ctx:
            handler.prepare({
                "type": "采购入库",
                "warehouse": "华东周转仓",
                "details": [{"item": "清越轴流散热风扇 16×30 mm / 24V", "quantity": 1}],
            })
        self.assertTrue(any("标准版 / 10 型" in c for c in ctx.exception.choices))

    def test_wms_shipment_order_create_allows_low_or_zero_stock_draft(self):
        client = _FakeWmsMesClient()
        handler = self._domain_handler(client, "wms_shipment_order_create")
        # Creating a PREPARE draft does NOT deduct stock on the backend (WmsShipmentOrderServiceImpl#createShipmentOrder),
        # so low-stock (inventory=2 < 5) and zero-stock (skuId 203 not in inventory) drafts must succeed cleanly.
        spec = handler.prepare({
            "type": "销售出库",
            "warehouse": "华东周转仓",
            "merchant": "北辰益诚电力技术有限责任公司",
            "remark": "华东客户调拨发货",
            "details": [{"item": "澜庭直线导轨 HG10-25", "quantity": 5, "price": 120}],
        })
        self.assertEqual(client.writes, [])
        self.assertEqual(spec.args["body"]["type"], 201)
        self.assertEqual(spec.args["body"]["merchantId"], 32)
        res = handler.dispatch(spec.args)
        self.assertTrue(res.content["verified"])

        # Zero-stock SKU draft also succeeds at prepare + dispatch (stock check happens at wms_order_complete).
        spec_zero = handler.prepare({
            "type": "销售出库",
            "warehouse": "华东周转仓",
            "merchant": "北辰益诚电力技术有限责任公司",
            "details": [
                {"item": "清越轴流散热风扇 16×30 mm / 24V", "spec": "加厚版 / 20 型", "quantity": 8},
            ],
        })
        self.assertEqual(spec_zero.args["body"]["details"][0]["skuId"], 203)
        res_zero = handler.dispatch(spec_zero.args)
        self.assertTrue(res_zero.content["verified"])

    def test_wms_order_complete_transitions_pending_and_refuses_finished(self):
        client = _FakeWmsMesClient()
        handler = self._status_handler(client, "wms_order_complete")

        spec = handler.prepare({"document_type": "待出库单", "no": "CK202610220005"})
        self.assertEqual(client.writes, [])
        res = handler.dispatch(spec.args)
        self.assertTrue(res.content["verified"])
        self.assertEqual(client.shipments[5]["status"], 4)

        with self.assertRaises(BusinessMutationRefusedError) as ctx:
            handler.prepare({"document_type": "出库单", "no": "CK202610220006"})
        self.assertEqual(ctx.exception.reason, "already_in_target_state")

        # Shipment completion pre-checks aggregated SKU inventory (split-line 6 + 6 = 12 > 10).
        with self.assertRaises(BusinessMutationRefusedError) as inv_ctx:
            handler.prepare({"document_type": "出库单", "no": "CK202610220007"})
        self.assertEqual(inv_ctx.exception.reason, "insufficient_inventory")

        # Single-line zero-stock completion also refuses pre-approval with insufficient_inventory.
        client.shipments[8] = {
            "id": 8, "no": "CK202610220008", "status": 0, "warehouseId": 1, "type": 201,
            "details": [{"skuId": 203, "quantity": 1}],
        }
        with self.assertRaises(BusinessMutationRefusedError) as zero_ctx:
            handler.prepare({"document_type": "出库单", "no": "CK202610220008"})
        self.assertEqual(zero_ctx.exception.reason, "insufficient_inventory")

    def test_wms_receipt_order_create_uses_session_anchor_date(self):
        client = _FakeWmsMesClient()
        handler = self._domain_handler(client, "wms_receipt_order_create")
        with turn_actor_reads(client, turn_context=SimpleNamespace(today="2026-10-25")):
            spec = handler.prepare({
                "type": "采购入库",
                "warehouse": "华东周转仓",
                "merchant": "观澜景信物流设备有限责任公司",
                "details": [{
                    "item": "清越轴流散热风扇 16×30 mm / 24V",
                    "spec": "标准版 / 10 型",
                    "quantity": 5,
                }],
            })
        body = spec.args["body"]
        expected_ms = int(datetime(2026, 10, 25, 0, 0, 0, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp() * 1000)
        self.assertEqual(body["orderTime"], expected_ms)
        self.assertTrue(body["no"].startswith("RK1025"), body["no"])

    def test_mes_work_order_create_binds_code_in_prepare_and_dispatches_once(self):
        client = _FakeWmsMesClient()
        handler = self._domain_handler(client, "mes_work_order_create")
        with turn_actor_reads(client, turn_context=SimpleNamespace(today="2026-10-25")):
            spec = handler.prepare({
                "name": "十月末网关补产工单",
                "type": "自行生产",
                "orderSourceType": "库存备货",
                "product": "朔方工业以太网网关 GW-616",
                "quantity": 40,
                "requestDate": "2026-10-30",
            })
        # Pre-approval must have zero write side effects and bind concrete code for approval.
        self.assertEqual(client.writes, [])
        bound_code = spec.args["body"]["code"]
        self.assertRegex(bound_code, r"^ORDER20261025[A-Z0-9]{6}$")
        self.assertTrue(any(ch.isalpha() for ch in bound_code[-6:]), bound_code)
        self.assertTrue(any("未使用系统编码规则" in str(d) for d in spec.details))

        res = handler.dispatch(spec.args)
        self.assertTrue(res.content["verified"])
        # Exactly one atomic POST dispatch — never calls mes/md/auto-code-record/generate.
        self.assertEqual(
            [p for _m, p, _b, _q in client.writes],
            ["mes/pro/work-order/create"],
        )
        created = client.work_orders[int(res.content["record_id"])]
        self.assertEqual(created["code"], bound_code)

    def test_mes_auto_code_avoids_existing_code_collision(self):
        seen_queries: list[str] = []

        class _CollisionClient:
            def get(self, _path, **params):
                code = params.get("code", "")
                seen_queries.append(code)
                if len(seen_queries) == 1:
                    return {"list": [{"id": 1, "code": code}], "total": 1}
                return {"list": [], "total": 0}

        dt = datetime(2026, 10, 25, 0, 0, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
        code = generate_mes_auto_code(
            _CollisionClient(),
            entity="mes/pro/work-order",
            rule_code="PRO_WORK_ORDER_CODE",
            today_dt=dt,
        )
        self.assertEqual(len(seen_queries), 2)
        self.assertEqual(code, seen_queries[1])
        self.assertRegex(code, r"^ORDER20261025[A-Z0-9]{6}$")
        self.assertTrue(any(ch.isalpha() for ch in code[-6:]), code)

    def test_compiled_vue_auto_code_and_create_record_dispatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            api_dir = root / "ui" / "src" / "api" / "mes" / "dv" / "repair"
            view_dir = root / "ui" / "src" / "views" / "mes" / "dv" / "repair"
            api_dir.mkdir(parents=True)
            view_dir.mkdir(parents=True)
            (api_dir / "index.ts").write_text(
                "export const DvRepairApi = {\n"
                "  createRepair: async (data: any) => {\n"
                "    return await request.post({ url: `/mes/dv/repair/create`, data })\n"
                "  }\n"
                "}\n",
                encoding="utf-8",
            )
            (view_dir / "RepairForm.vue").write_text(
                "<script setup lang=\"ts\">\n"
                "import { DvRepairApi } from '@/api/mes/dv/repair'\n"
                "import { AutoCodeRecordApi } from '@/api/mes/md/autocode/record'\n"
                "const generateCode = async () => {\n"
                "  formData.value.code = await AutoCodeRecordApi.generateAutoCode(MesAutoCodeRuleCode.DV_REPAIR_CODE)\n"
                "}\n"
                "const submit = async () => { await DvRepairApi.createRepair(formData.value) }\n"
                "</script>\n",
                encoding="utf-8",
            )
            defs, _cdefs, _vreq, _sv = _compile_vue_create_defaults(SimpleNamespace(root=root))
            self.assertIn("mes/dv/repair", defs)
            code_defs = [d for d in defs["mes/dv/repair"] if d.field == "code"]
            self.assertEqual(len(code_defs), 1)
            self.assertEqual(code_defs[0].value, "__MES_AUTO_CODE__:DV_REPAIR_CODE")

        # End-to-end CompiledCreateHandler prepare + dispatch + readback with auto-code default.
        client = _FakeWmsMesClient()
        port = YudaoConventionWritePort(client, _StubGoalData())
        port.verify_actor = lambda _ctx: "1"  # type: ignore[method-assign]
        repair_spec = CompiledCreateSpec(
            entity="mes/dv/repair",
            label="MES 维修工单",
            fields=(
                ConventionFieldSpec("code", "string", "维修单编码", required=True),
                ConventionFieldSpec("name", "string", "维修单名称", required=True),
                ConventionFieldSpec("machineryId", "integer", "设备", required=True, reference_entity="mes/dv/machinery"),
            ),
            defaults=(
                CompiledFieldDefault(
                    field="code",
                    kind="literal",
                    value="__MES_AUTO_CODE__:DV_REPAIR_CODE",
                    display="自动生成（编码规则 DV_REPAIR_CODE）",
                ),
            ),
        )
        port._creates = {"mes/dv/repair": repair_spec}
        handler = CompiledCreateHandler(port)
        with turn_actor_reads(client, turn_context=SimpleNamespace(today="2026-10-25")):
            prepared = handler.prepare({
                "entity": "mes/dv/repair",
                "fields": [
                    {"field": "name", "value": "数控车床主轴异响检修"},
                    {"field": "machineryId", "value": "数控车床"},
                ],
            })
        self.assertEqual(client.writes, [])
        bound_code = prepared.args["payload"]["code"]
        self.assertRegex(bound_code, r"^REPAIR20261025[A-Z0-9]{6}$")
        self.assertTrue(any(ch.isalpha() for ch in bound_code[-6:]), bound_code)

        result = handler.dispatch(prepared.args)
        self.assertTrue(result.content["verified"])
        self.assertEqual(
            [p for _m, p, _b, _q in client.writes],
            ["mes/dv/repair/create"],
        )
        created = client.repairs[int(result.content["record_id"])]
        self.assertEqual(created["code"], bound_code)

    def test_wms_module_cues_and_write_directory_ranking(self):
        mod, _src = resolve_effective_module(
            obs_or_route="/index",
            prompt="新建一张采购入库单，仓库选华东周转仓，往来企业选观澜景信，货品选清越散热风扇",
            candidate_modules={"erp", "wms"},
        )
        self.assertEqual(mod, "wms")

        hits = search_write_directory(
            "采购入库单",
            docs={},
            source=None,
            ui=None,
            prompt="新建一张采购入库单，仓库选华东周转仓，往来企业选观澜景信，货品选清越散热风扇",
            limit=4,
        )
        self.assertEqual(hits[0]["tool"], "wms_receipt_order_create")

        hits_complete = search_write_directory(
            "WMS 出库单 完成出库",
            docs={},
            source=None,
            ui=None,
            prompt="查一下出库管理里待出库单，帮我完成出库",
            limit=4,
        )
        self.assertEqual(hits_complete[0]["tool"], "wms_order_complete")

    def test_prepare_aggregate_payload_anchors_effect_time_to_session_date(self):
        from web_operation_agent.business.compiled_write_specs import (
            CompiledAggregateUpdateSpec,
            CompiledChildCollectionSpec,
        )
        client = _FakeWmsMesClient()
        port = YudaoConventionWritePort(client, _StubGoalData())
        agg_spec = CompiledAggregateUpdateSpec(
            entity="hrm/salary/employee-salary",
            label="员工薪资档案",
            fields=(),
            collections=(
                CompiledChildCollectionSpec(
                    name="salaryOptions",
                    label="薪资项",
                    fields=(ConventionFieldSpec("value", "number", "金额"),),
                ),
            ),
            readback_strategy="change_record_id",
        )
        stale_ms = int(datetime(2025, 1, 1, 0, 0, 0, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp() * 1000)
        payload = {"recordType": 2, "effectTime": stale_ms}
        with turn_actor_reads(client, turn_context=SimpleNamespace(today="2026-10-25")):
            extra = port.prepare_aggregate_payload(agg_spec, payload, current_record={"effectTime": stale_ms})
        expected_ms = int(datetime(2026, 10, 25, 0, 0, 0, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp() * 1000)
        self.assertEqual(payload["effectTime"], expected_ms)
        self.assertEqual(payload["changeReason"], 8)
        self.assertTrue(any("2026-10-25" in str(d) for d in extra))


if __name__ == "__main__":
    unittest.main()
