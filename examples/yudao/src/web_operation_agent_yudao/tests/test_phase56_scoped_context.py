"""Unit tests for Phase 56 scoped page-module context, compiled-writes modes, and reasoning plumbing."""
from __future__ import annotations

import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from web_operation_agent.business.convention_writes import resolve_write_route_capability
from web_operation_agent.modeling.spend import price_for

from web_operation_agent_yudao.conventions import REFERENCE_CONVENTIONS
from web_operation_agent.goal.conventions import load_conventions
from web_operation_agent_yudao.conventions.resolver import resolve_turn_conventions
from web_operation_agent_yudao.executor.domain_toolpacks import (
    YUDAO_DOMAIN_PACKS,
    format_domain_contract,
    search_write_directory,
)
from web_operation_agent_yudao.executor.page_module_context import (
    check_hub_cross_module_write_ambiguity,
    dedup_record_hits,
    entity_module,
    mask_literal_payloads,
    prioritize_find_record_hits,
    resolve_effective_module,
    route_module,
)
from web_operation_agent_yudao.executor.page_prompts import (
    apply_write_route_capability,
    structured_write_routing_rules,
    system_text,
)
from web_operation_agent_yudao.goal_compat.goal import YudaoGoalData
from web_operation_agent_yudao.goal_compat.page_goals import NativePageGoalPort
from web_operation_agent_yudao.host.application import YudaoApplication
from web_operation_agent_yudao.rules.skill_packages import packaged_skills
from web_operation_agent_yudao.writes.convention_writes import (
    YUDAO_SKILLS_ONLY_WRITE_ROUTE_CAPABILITY,
    YUDAO_WRITE_ROUTE_CAPABILITY,
    build_yudao_write_directory,
    get_compiled_writes_mode,
    get_yudao_write_route_capability,
    yudao_convention_tools,
)


class _StubClient:
    tenant = "1"

    def __init__(self, responses=None):
        self.responses = responses or {}

    def get(self, path: str, **params):
        key = path.lstrip("/")
        if key == "system/dict-data/simple-list":
            return [
                {"dictType": "crm_follow_up_type", "label": "电话", "value": "1"},
                {"dictType": "crm_customer_industry", "label": "IT", "value": "1"},
                {"dictType": "crm_customer_source", "label": "外呼", "value": "1"},
                {"dictType": "crm_customer_level", "label": "重点客户", "value": "1"},
                {"dictType": "system_user_sex", "label": "男", "value": "1"},
                {"dictType": "system_notice_type", "label": "公告", "value": "2"},
                {"dictType": "oa_announcement_type", "label": "行政公告", "value": "1"},
                {"dictType": "oa_priority", "label": "重要", "value": "2"},
            ]
        if key == "system/auth/get-permission-info":
            return {"user": {"id": 1, "nickname": "管理员", "deptId": 100}, "roles": ["super_admin"], "menus": []}
        val = self.responses.get(key)
        return val(params) if callable(val) else (val if val is not None else [])


def _sample_openapi() -> dict:
    return {
        "paths": {
            "/admin-api/wms/warehouse/create": {
                "post": {
                    "tags": ["管理后台 - WMS 仓库"],
                    "summary": "创建仓库",
                    "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/WmsWarehouseSaveReqVO"}}}},
                    "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultLong"}}}}},
                }
            },
            "/admin-api/wms/warehouse/get": {
                "get": {
                    "tags": ["管理后台 - WMS 仓库"],
                    "summary": "获得仓库",
                    "parameters": [{"name": "id", "in": "query", "required": True, "schema": {"type": "integer"}}],
                    "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultWmsWarehouseRespVO"}}}}},
                }
            },
            "/admin-api/mes/dv/check-plan/create": {
                "post": {
                    "tags": ["管理后台 - MES 点检计划"],
                    "summary": "创建点检计划",
                    "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/MesCheckPlanSaveReqVO"}}}},
                    "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultLong"}}}}},
                }
            },
            "/admin-api/mes/dv/check-plan/get": {
                "get": {
                    "tags": ["管理后台 - MES 点检计划"],
                    "summary": "获得点检计划",
                    "parameters": [{"name": "id", "in": "query", "required": True, "schema": {"type": "integer"}}],
                    "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultMesCheckPlanRespVO"}}}}},
                }
            },
        },
        "components": {
            "schemas": {
                "CommonResultLong": {"type": "object", "properties": {"code": {"type": "integer"}, "data": {"type": "integer"}}},
                "WmsWarehouseSaveReqVO": {
                    "type": "object",
                    "required": ["name", "code"],
                    "properties": {
                        "id": {"type": "integer"},
                        "name": {"type": "string", "description": "仓库名称"},
                        "code": {"type": "string", "description": "仓库编码"},
                    },
                },
                "CommonResultWmsWarehouseRespVO": {
                    "type": "object",
                    "properties": {"code": {"type": "integer"}, "data": {"$ref": "#/components/schemas/WmsWarehouseRespVO"}},
                },
                "WmsWarehouseRespVO": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "integer"},
                        "name": {"type": "string", "description": "仓库名称"},
                        "code": {"type": "string", "description": "仓库编码"},
                    },
                },
                "MesCheckPlanSaveReqVO": {
                    "type": "object",
                    "required": ["name", "machineryTypeId"],
                    "properties": {
                        "id": {"type": "integer"},
                        "name": {"type": "string", "description": "计划名称"},
                        "machineryTypeId": {"type": "integer", "description": "设备类型编号"},
                    },
                },
                "CommonResultMesCheckPlanRespVO": {
                    "type": "object",
                    "properties": {"code": {"type": "integer"}, "data": {"$ref": "#/components/schemas/MesCheckPlanRespVO"}},
                },
                "MesCheckPlanRespVO": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "integer"},
                        "name": {"type": "string", "description": "计划名称"},
                        "machineryTypeId": {"type": "integer", "description": "设备类型编号"},
                    },
                },
            }
        },
    }


class Phase56ScopedContextTests(unittest.TestCase):
    def test_gpt62_sol_registered_in_prices(self):
        p = price_for("gpt-6.2-sol", self_hosted=False)
        self.assertEqual(p["currency"], "CNY")
        self.assertGreater(p["output_per_m"], 0)

    def test_nine_fine_grained_modules_separate_erp_and_wms(self):
        self.assertEqual(route_module("/index"), "hub")
        self.assertEqual(route_module("/"), "hub")
        self.assertEqual(route_module("/erp/purchase-order"), "erp")
        self.assertEqual(route_module("/wms/receipt-order"), "wms")
        self.assertEqual(route_module("http://localhost:40001/#/mall/product/spu?tab=1"), "mall")
        self.assertEqual(route_module("/statistics/trade"), "mall")
        self.assertEqual(route_module("/im/message"), "oa")
        self.assertEqual(route_module("/ai/chat"), "system")
        self.assertEqual(len(YUDAO_DOMAIN_PACKS), 8)

    def test_anti_hijack_prompt_clue_overrides_cross_module_page(self):
        # Standing on /wms/receipt-order asking about CRM receivable plan for homonym "星河科技"
        eff_mod, src = resolve_effective_module(
            obs_or_route="/wms/receipt-order",
            prompt="查一下星河科技的回款计划",
            candidate_modules={"wms", "crm", "erp"},
        )
        self.assertEqual((eff_mod, src), ("crm", "prompt"))

        # Literal remark mentioning "回款" inside quotes must NOT trigger CRM module override
        masked = mask_literal_payloads("把华南仓的备注改为“用于回款单据归档”")
        self.assertNotIn("回款", masked)
        eff_mod2, src2 = resolve_effective_module(
            obs_or_route="/wms/receipt-order",
            prompt="把华南仓的备注改为“用于回款单据归档”",
            candidate_modules={"wms", "erp"},
        )
        self.assertEqual((eff_mod2, src2), ("wms", "page"))

    def test_find_record_dedup_page_priority_and_hub_options(self):
        raw_hits = [
            ("erp/warehouse", (("11", "华南仓", "/erp/warehouse"),)),
            ("wms/warehouse", (("22", "华南仓", "/wms/warehouse"), ("22", "华南仓", "/wms/warehouse"))),
        ]
        self.assertEqual(len(dedup_record_hits(raw_hits)[1][1]), 1)

        # On /wms/receipt-order (`same_module_sibling`): WMS wins, no hub_options, primary_hits has 1 unique record
        ordered, primary, banner, opts = prioritize_find_record_hits(
            raw_hits,
            name="华南仓",
            obs_or_route=SimpleNamespace(page_route="/wms/receipt-order", url="http://localhost:40001/wms/receipt-order"),
            prompt="查一下华南仓的负责人",
            labels={"erp/warehouse": "ERP 仓库", "wms/warehouse": "WMS 仓库"},
        )
        self.assertEqual(ordered[0][0], "wms/warehouse")
        self.assertEqual(len(primary), 1)
        self.assertIn("WMS 仓储管理", banner)
        self.assertEqual(opts, [])

        # On /index (`hub`) with no clues: returns 2 clickable options (capped <= 4)
        ordered_hub, primary_hub, banner_hub, opts_hub = prioritize_find_record_hits(
            raw_hits,
            name="华南仓",
            obs_or_route=SimpleNamespace(page_route="/index", url="http://localhost:40001/index"),
            prompt="打开华南仓详情",
            labels={"erp/warehouse": "ERP 仓库", "wms/warehouse": "WMS 仓库"},
        )
        self.assertEqual(primary_hub, [])
        self.assertEqual(len(opts_hub), 2)
        self.assertIn("跨模块同名提示", banner_hub)

        # Second turn after user answered (`earlier_requests` non-empty): never re-prompts
        _, _, _, opts_turn2 = prioritize_find_record_hits(
            raw_hits,
            name="华南仓",
            obs_or_route=SimpleNamespace(page_route="/index", url="http://localhost:40001/index"),
            prompt="不确定，你看着办",
            earlier_requests=("打开华南仓详情",),
        )
        self.assertEqual(opts_turn2, [])

    def test_hub_write_ambiguity_guards_and_exemptions(self):
        hub_obs = SimpleNamespace(page_route="/index", url="http://localhost:40001/index", elements=())
        wms_obs = SimpleNamespace(page_route="/wms/receipt-order", url="http://localhost:40001/wms/receipt-order", elements=())

        # 1. `system/dept` is single-resource -> never flagged on /index
        self.assertIsNone(
            check_hub_cross_module_write_ambiguity(
                entity="system/dept",
                is_create=True,
                supplied_keys={"name", "parent", "sort", "status"},
                obs_or_route=hub_obs,
                current_request="新建一个部门叫平台研发部",
            )
        )

        # 2. OA 置顶/重要 cue proposed against `system/notice` -> directs to `oa/announcement` without asking user
        wrong_mod = check_hub_cross_module_write_ambiguity(
            entity="system/notice",
            is_create=True,
            supplied_keys={"title", "content", "type", "status"},
            obs_or_route=hub_obs,
            current_request="发布一条置顶的重要公告，标题为系统升级通知",
        )
        self.assertIsNotNone(wrong_mod)
        self.assertEqual(wrong_mod[1], ())
        self.assertIn("oa/announcement", wrong_mod[0])

        # 3. Bare warehouse create on /index with no ERP/WMS clue -> returns 2 module choices
        amb_wh = check_hub_cross_module_write_ambiguity(
            entity="erp/warehouse",
            is_create=True,
            supplied_keys={"name", "status"},
            obs_or_route=hub_obs,
            current_request="帮我新建一个仓库叫华北备件仓，状态开启",
        )
        self.assertIsNotNone(amb_wh)
        self.assertEqual(len(amb_wh[1]), 2)

        # 4. Same bare warehouse create while standing on `/wms/receipt-order` -> exempted!
        self.assertIsNone(
            check_hub_cross_module_write_ambiguity(
                entity="wms/warehouse",
                is_create=True,
                supplied_keys={"name"},
                obs_or_route=wms_obs,
                current_request="帮我新建一个仓库叫华北备件仓",
            )
        )

        # 5. Update on /index when sibling module does NOT have the record -> exempted!
        self.assertIsNone(
            check_hub_cross_module_write_ambiguity(
                entity="crm/customer",
                is_create=False,
                target_name="唯一科技",
                obs_or_route=hub_obs,
                current_request="把唯一科技的备注改成VIP",
                sibling_record_checker=lambda _sib, _nm: False,
            )
        )
        # Update on /index when sibling module DOES have the exact homonym record -> choices returned
        amb_upd = check_hub_cross_module_write_ambiguity(
            entity="crm/customer",
            is_create=False,
            target_name="星河科技",
            obs_or_route=hub_obs,
            current_request="把星河科技的备注改成重点跟进",
            sibling_record_checker=lambda sib, _nm: sib == "erp/customer",
        )
        self.assertIsNotNone(amb_upd)
        self.assertEqual(len(amb_upd[1]), 2)

    def test_conventions_resolver_sibling_suppression_and_cross_module_preservation(self):
        convs = load_conventions(REFERENCE_CONVENTIONS)

        class _FakeGoalData:
            def _known(self):
                return SimpleNamespace(
                    pages=(
                        SimpleNamespace(entity="crm/customer", key="/crm/customer", label="客户管理", breadcrumb="CRM > 客户管理"),
                        SimpleNamespace(entity="erp/customer", key="/erp/customer", label="客户信息", breadcrumb="ERP > 客户信息"),
                        SimpleNamespace(entity="erp/purchase-order", key="/erp/purchase-order", label="采购订单", breadcrumb="ERP > 采购订单"),
                        SimpleNamespace(entity="wms/receipt-order", key="/wms/receipt-order", label="入库单", breadcrumb="WMS > 入库单"),
                        SimpleNamespace(entity="crm/contract", key="/crm/contract", label="合同", breadcrumb="CRM > 合同"),
                    ),
                    entities=(),
                )

            def route_entity(self, route):
                return {
                    "/erp/purchase-order": "erp/purchase-order",
                    "/wms/receipt-order": "wms/receipt-order",
                }.get(route, "")

            def page_words(self, *, entity="", route=""):
                if route == "/erp/purchase-order":
                    return ("采购单号", "供应商", "状态")
                if route == "/wms/receipt-order":
                    return ("入库单号", "仓库", "客户备注")
                return ()

        gd = _FakeGoalData()
        # Standing on `/erp/purchase-order` asking "有多少个客户": `客户 -> crm/customer` suppressed because ERP has `erp/customer`!
        res_erp = resolve_turn_conventions(convs, prompt="当前一共有多少个客户", goal_data=gd, active_route="/erp/purchase-order")
        suppressed_terms = {t for s in res_erp.suppressed for t in s.convention.terms}
        self.assertIn("客户", suppressed_terms)

        # Standing on `/wms/receipt-order` asking "已成交的合同有多少": `成交` convention stays active!
        res_wms = resolve_turn_conventions(convs, prompt="已成交的合同有多少", goal_data=gd, active_route="/wms/receipt-order")
        active_terms = {t for c in res_wms.active for t in c.terms}
        self.assertIn("成交", active_terms)

    def test_compiled_writes_modes_skills_only_and_clean_flat(self):
        docs = _sample_openapi()
        client = _StubClient()

        # 1. `skills_only`: 39 curated Skill operations stay intact, 0 compiled tools, startup succeeds!
        with patch.dict(os.environ, {"WOA_COMPILED_WRITES_MODE": "skills_only"}):
            self.assertEqual(get_compiled_writes_mode(), "skills_only")
            self.assertEqual(get_yudao_write_route_capability(), YUDAO_SKILLS_ONLY_WRITE_ROUTE_CAPABILITY)
            self.assertEqual(yudao_convention_tools(client, YudaoGoalData(client, docs)), ())
            skills = packaged_skills()
            skill_names = {s.name for s in skills.artifacts}
            self.assertNotIn("convention-record-mutation", skill_names)
            self.assertEqual(len(skill_names), 24)

            app = YudaoApplication(
                "http://localhost:40001",
                None,
                docs,
                client=client,
                native_tabs=True,
                native_navigation=True,
                page_write_guard="/woa/page-guard.js",
                native_writes=True,
            )
            op_names = {d.name for d in app.ports.operations.tools.definitions}
            self.assertEqual(len(op_names), 39)
            self.assertNotIn("create_record", op_names)
            self.assertEqual(resolve_write_route_capability(app.goal_port), YUDAO_SKILLS_ONLY_WRITE_ROUTE_CAPABILITY)

            rules = structured_write_routing_rules(YUDAO_SKILLS_ONLY_WRITE_ROUTE_CAPABILITY, ops_available=True)
            self.assertNotIn("create_record", rules)
            self.assertIn("统一打开目标业务页面的原生表单", rules)

            base = system_text(user="管理员", date="2026-11-28", tz="Asia/Shanghai")
            applied = apply_write_route_capability(
                base,
                YUDAO_SKILLS_ONLY_WRITE_ROUTE_CAPABILITY,
                native_submit=True,
                direct_skill_operations=True,
                ops_available=True,
            )
            self.assertNotIn("create_record", applied)

            for pack in YUDAO_DOMAIN_PACKS:
                rendered = format_domain_contract(pack, writes_enabled=True, docs=docs)
                self.assertNotIn("create_record", rendered)
                self.assertNotIn("assign_record_relations", rendered)

        # 2. `clean_flat`: keeps clean flat `wms/warehouse` (`code` + `name`), prunes unbound required `*Id` (`mes/dv/check-plan` `machineryTypeId`)
        with patch.dict(os.environ, {"WOA_COMPILED_WRITES_MODE": "clean_flat"}):
            self.assertEqual(get_compiled_writes_mode(), "clean_flat")
            self.assertEqual(get_yudao_write_route_capability(), YUDAO_WRITE_ROUTE_CAPABILITY)
            wdir = build_yudao_write_directory(docs=docs)
            compiled_creates = {e["entity"] for e in wdir if e["kind"] == "compiled_create"}
            self.assertIn("wms/warehouse", compiled_creates)
            self.assertNotIn("mes/dv/check-plan", compiled_creates)

            # Page-module boost in `search_write_directory`
            hits_wms = search_write_directory("新建仓库", docs=docs, page_route="/wms/receipt-order")
            self.assertEqual(hits_wms[0]["entity"], "wms/warehouse")


if __name__ == "__main__":
    unittest.main()
