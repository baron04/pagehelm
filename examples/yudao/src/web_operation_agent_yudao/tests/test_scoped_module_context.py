"""Unit tests for scoped page-module context, compiled-writes modes, and reasoning plumbing."""
from __future__ import annotations

import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from web_operation_agent.business.compiled_writes import compiled_write_tool_definitions
from web_operation_agent.business.convention_writes import (
    ConventionFieldSpec,
    WriteRouteCapability,
    resolve_write_route_capability,
    validate_single_field_provenance,
)
from web_operation_agent.business.errors import BusinessToolRequestError
from web_operation_agent.execution.value_source import SourceLedger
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
    resolve_prompt_module_clues,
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
    YUDAO_SKILLS_PLUS_LIGHT_WRITE_ROUTE_CAPABILITY,
    YUDAO_WRITE_ROUTE_CAPABILITY,
    YudaoConventionWritePort,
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


class ScopedModuleContextTests(unittest.TestCase):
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

        # 6. `发条通知` maps to system/notice without hub ambiguity; bare `发条公告` stays ambiguous
        self.assertIsNone(
            check_hub_cross_module_write_ambiguity(
                entity="system/notice",
                is_create=True,
                supplied_keys={"title", "content", "type", "status"},
                obs_or_route=hub_obs,
                current_request="发条通知：周五下午全员消防演练",
            )
        )
        amb_ann = check_hub_cross_module_write_ambiguity(
            entity="system/notice",
            is_create=True,
            supplied_keys={"title", "content", "type", "status"},
            obs_or_route=hub_obs,
            current_request="发条公告：周五放假",
        )
        self.assertIsNotNone(amb_ann)
        self.assertEqual(len(amb_ann[1]), 2)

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

        # 1. `skills_only`: 53 curated Skill operations stay intact, 0 compiled tools, startup succeeds!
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
            self.assertEqual(len(op_names), 56)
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

        # 2. Default (unset `WOA_COMPILED_WRITES_MODE`) resolves to `clean_flat`: keeps clean flat `wms/warehouse` (`code` + `name`), prunes unbound required `*Id` (`mes/dv/check-plan` `machineryTypeId`)
        env_no_mode = {k: v for k, v in os.environ.items() if k != "WOA_COMPILED_WRITES_MODE"}
        with patch.dict(os.environ, env_no_mode, clear=True):
            self.assertEqual(get_compiled_writes_mode(), "clean_flat")
            self.assertEqual(get_yudao_write_route_capability(), YUDAO_WRITE_ROUTE_CAPABILITY)
            wdir = build_yudao_write_directory(docs=docs)
            compiled_creates = {e["entity"] for e in wdir if e["kind"] == "compiled_create"}
            self.assertIn("wms/warehouse", compiled_creates)
            self.assertNotIn("mes/dv/check-plan", compiled_creates)

            # Page-module boost in `search_write_directory`
            hits_wms = search_write_directory("新建仓库", docs=docs, page_route="/wms/receipt-order")
            self.assertEqual(hits_wms[0]["entity"], "wms/warehouse")

    def test_p56c_002_crm_page_suppresses_product_convention_and_ranks_search_api(self):
        from web_operation_agent_yudao.executor.actor_knowledge import ActorKnowledge

        convs = load_conventions(REFERENCE_CONVENTIONS)

        class _CrmProductGoalData:
            def _known(self):
                return SimpleNamespace(
                    pages=(
                        SimpleNamespace(entity="crm/clue", key="/crm/clue", label="线索管理", breadcrumb="CRM > 线索管理"),
                        SimpleNamespace(entity="crm/product", key="/crm/product", label="产品管理", breadcrumb="CRM > 产品管理"),
                        SimpleNamespace(entity="erp/product", key="/erp/product", label="产品信息", breadcrumb="ERP > 产品信息"),
                    ),
                    entities=(),
                )

            def route_entity(self, route):
                return {"/crm/clue": "crm/clue", "/crm/product": "crm/product"}.get(route, "")

            def page_words(self, *, entity="", route=""):
                if route == "/crm/clue":
                    return ("线索名称", "来源", "备注")
                return ()

        res_crm = resolve_turn_conventions(
            convs,
            prompt="查一下线索关联产品的价格与单位",
            goal_data=_CrmProductGoalData(),
            active_route="/crm/clue",
        )
        suppressed_terms = {t for s in res_crm.suppressed for t in s.convention.terms}
        self.assertIn("产品", suppressed_terms)

        # Cross-module explicit ERP clue must preserve `产品 -> erp/product`
        res_explicit_erp = resolve_turn_conventions(
            convs,
            prompt="查一下 ERP 产品的采购价",
            goal_data=_CrmProductGoalData(),
            active_route="/crm/clue",
        )
        active_terms = {t for c in res_explicit_erp.active for t in c.terms}
        self.assertIn("产品", active_terms)

        # search_api prioritizes `crm/product` on `/crm/clue` and adds module-context banner
        prod_docs = {
            "paths": {
                "/admin-api/erp/product/page": {
                    "get": {
                        "tags": ["管理后台 - ERP 产品信息"],
                        "summary": "获得ERP产品分页",
                        "parameters": [{"name": "name", "in": "query", "schema": {"type": "string"}}],
                        "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultPageResultErpProductRespVO"}}}}},
                    }
                },
                "/admin-api/crm/product/page": {
                    "get": {
                        "tags": ["管理后台 - CRM 产品"],
                        "summary": "获得CRM产品分页",
                        "parameters": [{"name": "name", "in": "query", "schema": {"type": "string"}}],
                        "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultPageResultCrmProductRespVO"}}}}},
                    }
                },
            },
            "components": {
                "schemas": {
                    "CommonResultPageResultErpProductRespVO": {
                        "type": "object",
                        "properties": {"data": {"type": "object", "properties": {"list": {"type": "array", "items": {"$ref": "#/components/schemas/ErpProductRespVO"}}}}},
                    },
                    "ErpProductRespVO": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string", "description": "产品名称"},
                            "salePrice": {"type": "number", "description": "销售价格"},
                            "purchasePrice": {"type": "number", "description": "采购价格"},
                            "unitName": {"type": "string", "description": "单位"},
                        },
                    },
                    "CommonResultPageResultCrmProductRespVO": {
                        "type": "object",
                        "properties": {"data": {"type": "object", "properties": {"list": {"type": "array", "items": {"$ref": "#/components/schemas/CrmProductRespVO"}}}}},
                    },
                    "CrmProductRespVO": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string", "description": "产品名称"},
                            "price": {"type": "number", "description": "价格"},
                            "unit": {"type": "string", "description": "单位"},
                        },
                    },
                }
            },
        }
        ak = ActorKnowledge(_StubClient(), prod_docs)
        txt = ak.search_api("产品 价格 单位", page_route="/crm/clue", prompt="查一下产品价格和单位")
        self.assertIn("【页面模块上下文：当前页面位于 CRM 客户管理", txt)
        first_api_line = next(line for line in txt.splitlines() if line.startswith("GET "))
        self.assertIn("/admin-api/crm/product/page", first_api_line)

    def test_p56c_004_warehouse_sort_does_not_bypass_hub_homonym_check(self):
        hub_obs = SimpleNamespace(page_route="/index", url="http://localhost:40001/index", elements=())
        amb = check_hub_cross_module_write_ambiguity(
            entity="erp/warehouse",
            is_create=True,
            supplied_keys={"name", "sort", "remark"},
            obs_or_route=hub_obs,
            current_request="帮我新建一个仓库叫华南备件周转仓，排序10，备注广州片区售后备件周转",
        )
        self.assertIsNotNone(amb)
        self.assertEqual(len(amb[1]), 2)
        self.assertIn("ERP", amb[1][0])

    def test_write_pipeline_enum_orthographic_folding_and_skills_notice_composable_title(self):
        client = _StubClient()
        docs = _sample_openapi()
        # Add promotion_product_scope with rare glyph "劵" and validate_type with "之"
        orig_get = client.get

        def _get_with_coupon(path: str, **params):
            if path.lstrip("/") == "system/dict-data/simple-list":
                return [
                    *orig_get(path, **params),
                    {"dictType": "promotion_product_scope", "label": "通用劵", "value": "1"},
                    {"dictType": "promotion_validity_type", "label": "领取之后", "value": "2"},
                ]
            return orig_get(path, **params)

        client.get = _get_with_coupon
        gd = YudaoGoalData(client, docs)
        port = YudaoConventionWritePort(client, gd)

        # Resolve "通用券" -> dictionary code 1 ("通用劵")
        code, lbl, _info = port._resolve_dict_choice("promotion_product_scope", "通用券", "integer")
        self.assertEqual((code, lbl), (1, "通用劵"))

        # Enum provenance accepts "通用券" against "通用劵" and "领取后" against "领取之后"
        f_scope = ConventionFieldSpec("productScope", "integer", label="优惠劵类型", enum_type="promotion_product_scope")
        validate_single_field_provenance(
            f_scope,
            "通用劵",
            texts=("新建一张通用券",),
            prompt="新建一张通用券",
            joined_words="新建一张通用券",
            ledger=SourceLedger(),
            receipt_vals=(),
            existing_values=None,
            enum_tokens_fn=port.enum_provenance_tokens,
        )
        f_val = ConventionFieldSpec("validityType", "integer", label="有效期类型", enum_type="promotion_validity_type")
        validate_single_field_provenance(
            f_val,
            "领取之后",
            texts=("满100减20，领取后7天内有效",),
            prompt="满100减20，领取后7天内有效",
            joined_words="满100减20，领取后7天内有效",
            ledger=SourceLedger(),
            receipt_vals=(),
            existing_values=None,
            enum_tokens_fn=port.enum_provenance_tokens,
        )
        with self.assertRaises(BusinessToolRequestError):
            validate_single_field_provenance(
                f_scope,
                "商品劵",
                texts=("新建一张通用券",),
                prompt="新建一张通用券",
                joined_words="新建一张通用券",
                ledger=SourceLedger(),
                receipt_vals=(),
                existing_values=None,
                enum_tokens_fn=port.enum_provenance_tokens,
            )

    def test_skills_plus_light_mode_registers_only_status_and_relations(self):
        docs = _sample_openapi()
        docs["paths"]["/admin-api/wms/warehouse/update-status"] = {
            "put": {
                "tags": ["管理后台 - WMS 仓库"],
                "summary": "更新仓库状态",
                "requestBody": {"content": {"application/json": {"schema": {"type": "object", "required": ["id", "status"], "properties": {"id": {"type": "integer"}, "status": {"type": "integer"}}}}}},
                "responses": {"200": {"content": {"*/*": {"schema": {"type": "object"}}}}},
            }
        }
        client = _StubClient()
        cap_default = WriteRouteCapability(compiled_api_writes=True)
        self.assertTrue(cap_default.has_compiled_create_update)
        self.assertFalse(YUDAO_SKILLS_PLUS_LIGHT_WRITE_ROUTE_CAPABILITY.has_compiled_create_update)

        with patch.dict(os.environ, {"WOA_COMPILED_WRITES_MODE": "skills_plus_light"}):
            self.assertEqual(get_compiled_writes_mode(), "skills_plus_light")
            self.assertEqual(get_yudao_write_route_capability(), YUDAO_SKILLS_PLUS_LIGHT_WRITE_ROUTE_CAPABILITY)
            conv_tools = yudao_convention_tools(client, YudaoGoalData(client, docs))
            self.assertEqual([t.name for t in conv_tools], ["toggle_record_status", "assign_record_relations"])

            wdir = build_yudao_write_directory(docs=docs)
            kinds = {e["kind"] for e in wdir}
            self.assertNotIn("compiled_create", kinds)
            self.assertNotIn("compiled_update", kinds)
            self.assertNotIn("compiled_aggregate_update", kinds)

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
            self.assertEqual(len(op_names), 58)  # 56 curated Skill ops + toggle_record_status + assign_record_relations
            self.assertNotIn("create_record", op_names)
            self.assertNotIn("update_record", op_names)
            self.assertIn("toggle_record_status", op_names)
            self.assertIn("assign_record_relations", op_names)

            rules = structured_write_routing_rules(YUDAO_SKILLS_PLUS_LIGHT_WRITE_ROUTE_CAPABILITY, ops_available=True)
            self.assertIn("toggle_record_status", rules)
            self.assertNotIn("create_record", rules)
            self.assertIn("统一打开目标业务页面的原生表单", rules)

            for pack in YUDAO_DOMAIN_PACKS:
                rendered = format_domain_contract(pack, writes_enabled=True, docs=docs)
                self.assertNotIn("create_record(", rendered)
                self.assertNotIn("update_record(", rendered)

    def test_p56_r3_suggest_non_destructive_subsumption_and_page_filtering(self):
        from web_operation_agent_yudao.executor.actor_knowledge import ActorKnowledge

        prod_docs = {
            "paths": {
                "/admin-api/erp/product/page": {
                    "get": {
                        "tags": ["管理后台 - ERP 产品"],
                        "summary": "获得ERP产品分页",
                        "parameters": [{"name": "name", "in": "query", "schema": {"type": "string"}}],
                        "responses": {"200": {"content": {"*/*": {"schema": {"type": "object"}}}}},
                    }
                },
                "/admin-api/crm/product/page": {
                    "get": {
                        "tags": ["管理后台 - CRM 产品"],
                        "summary": "获得CRM产品分页",
                        "parameters": [{"name": "name", "in": "query", "schema": {"type": "string"}}],
                        "responses": {"200": {"content": {"*/*": {"schema": {"type": "object"}}}}},
                    }
                },
                "/admin-api/erp/product-unit/page": {
                    "get": {
                        "tags": ["管理后台 - ERP 产品单位"],
                        "summary": "获得ERP产品单位分页",
                        "parameters": [{"name": "name", "in": "query", "schema": {"type": "string"}}],
                        "responses": {"200": {"content": {"*/*": {"schema": {"type": "object"}}}}},
                    }
                },
                "/admin-api/wms/warehouse/page": {
                    "get": {
                        "tags": ["管理后台 - WMS 仓库"],
                        "summary": "获得WMS仓库分页",
                        "parameters": [],
                        "responses": {"200": {"content": {"*/*": {"schema": {"type": "object"}}}}},
                    }
                },
                "/admin-api/erp/warehouse/page": {
                    "get": {
                        "tags": ["管理后台 - ERP 仓库"],
                        "summary": "获得ERP仓库分页",
                        "parameters": [],
                        "responses": {"200": {"content": {"*/*": {"schema": {"type": "object"}}}}},
                    }
                },
                "/admin-api/mes/wm/warehouse/page": {
                    "get": {
                        "tags": ["管理后台 - MES 仓库"],
                        "summary": "获得MES仓库分页",
                        "parameters": [],
                        "responses": {"200": {"content": {"*/*": {"schema": {"type": "object"}}}}},
                    }
                },
            },
            "components": {"schemas": {}},
        }
        client = _StubClient()

        def _get_menus(path: str, **params):
            if path.lstrip("/") == "system/auth/get-permission-info":
                return {
                    "user": {"nickname": "测试"},
                    "menus": [
                        {"name": "ERP 系统", "path": "/erp", "children": [
                            {"name": "产品信息", "path": "/erp/product/product", "component": "erp/product/product/index"},
                            {"name": "产品单位", "path": "/erp/product/unit", "component": "erp/product/unit/index"},
                            {"name": "仓库信息", "path": "/erp/stock/warehouse", "component": "erp/stock/warehouse/index"},
                        ]},
                        {"name": "CRM 系统", "path": "/crm", "children": [
                            {"name": "产品管理", "path": "/crm/product", "component": "crm/product/index"},
                        ]},
                        {"name": "WMS 系统", "path": "/wms", "children": [
                            {"name": "仓库管理", "path": "/wms/md/warehouse", "component": "wms/md/warehouse/index"},
                        ]},
                    ],
                }
            return []

        client.get = _get_menus
        ak = ActorKnowledge(client, prod_docs)

        # p56c-002: on /crm/clue asking 产品 + 产品单位 keeps crm/product AND erp/product-unit, drops erp/product
        s002 = ak.suggest("帮我查一下产品「X」的价格和产品单位分别是什么？", page_route="/crm/clue")
        self.assertIn("【页面模块上下文：当前页面位于 CRM 客户管理", s002)
        self.assertIn("/admin-api/crm/product/page", s002)
        self.assertIn("/admin-api/erp/product-unit/page", s002)
        self.assertNotIn("/admin-api/erp/product/page", s002)
        self.assertIn("页面 /crm/product", s002)
        self.assertIn("页面 /erp/product/unit", s002)
        self.assertNotIn("页面 /erp/product/product", s002)

        # Standalone 产品单位 still subsumes 产品
        s_unit = ak.suggest("查一下所有产品单位列表", page_route="/index")
        self.assertIn("/admin-api/erp/product-unit/page", s_unit)
        self.assertNotIn("/admin-api/erp/product/page", s_unit)
        self.assertNotIn("/admin-api/crm/product/page", s_unit)

        # p56c-001: on /wms/receipt filters out erp/mes warehouse homonyms and shows page banner
        s001 = ak.suggest("咱们现在一共配了几个仓库？", page_route="/wms/receipt")
        self.assertIn("【页面模块上下文：当前页面位于 WMS 仓储管理", s001)
        self.assertIn("/admin-api/wms/warehouse/page", s001)
        self.assertNotIn("/admin-api/erp/warehouse/page", s001)
        self.assertNotIn("/admin-api/mes/wm/warehouse/page", s001)
        self.assertIn("页面 /wms/md/warehouse", s001)
        self.assertNotIn("页面 /erp/stock/warehouse", s001)

        # Hub (/index) preserves multi-module candidates
        s_hub = ak.suggest("帮我新建一个仓库", page_route="/index")
        self.assertNotIn("【页面模块上下文", s_hub)
        self.assertIn("/admin-api/wms/warehouse/page", s_hub)
        self.assertIn("/admin-api/erp/warehouse/page", s_hub)

        # Convention resolution for 002 suppresses "产品" even when "erp/product-unit" is in targets
        class _CrmProductWithUnitGoalData:
            def _known(self):
                return SimpleNamespace(
                    pages=(
                        SimpleNamespace(entity="crm/clue", key="/crm/clue", label="线索管理", breadcrumb="CRM > 线索管理"),
                        SimpleNamespace(entity="crm/product", key="/crm/product", label="产品管理", breadcrumb="CRM > 产品管理"),
                        SimpleNamespace(entity="erp/product", key="/erp/product/product", label="产品信息", breadcrumb="ERP > 产品信息"),
                        SimpleNamespace(entity="erp/product-unit", key="/erp/product/unit", label="产品单位", breadcrumb="ERP > 产品单位"),
                    ),
                    entities=(),
                )

            def route_entity(self, route):
                return {"/crm/clue": "crm/clue", "/crm/product": "crm/product", "/erp/product/unit": "erp/product-unit"}.get(route, "")

            def page_words(self, *, entity="", route=""):
                return ()

        res = resolve_turn_conventions(
            load_conventions(REFERENCE_CONVENTIONS),
            prompt="帮我查一下产品「X」的价格和产品单位分别是什么？",
            goal_data=_CrmProductWithUnitGoalData(),
            knowledge=ak,
            active_route="/crm/clue",
        )
        sup_terms = {t for s in res.suppressed for t in getattr(s.convention, "terms", ())}
        self.assertIn("产品", sup_terms)

    def test_p56_r3_precheck_runs_before_missing_required_field_on_hub_warehouse(self):
        from web_operation_agent_yudao.executor.slim_loop import YudaoTurnExecutor

        loop = object.__new__(YudaoTurnExecutor)
        loop._earlier_words = ()
        loop.goal_port = SimpleNamespace(data=None)
        loop.knowledge = SimpleNamespace(turn_targets=None)
        s = SimpleNamespace(
            obs=SimpleNamespace(page_route="/index", url="http://localhost:40001/index", elements=()),
            message=SimpleNamespace(text="帮我新建一个仓库，名称叫「华南备件周转仓」，排序填 10，备注写「广州片区售后备件周转」。"),
        )
        res = loop._precheck_propose(
            s,
            None,
            "erp_warehouse_create",
            {"name": "华南备件周转仓", "sort": 10, "remark": "广州片区售后备件周转"},
            {},
        )
        self.assertIsNotNone(res)
        self.assertEqual(res.state, "needs_input")
        self.assertEqual(res.error_code, "cross_module_ambiguous")
        self.assertEqual(len(res.input_options), 2)

    def test_p56_integrated_skills_only_load_skill_precheck_and_wrong_row_guard(self):
        from web_operation_agent.execution.model_loop_contracts import LoopToolResult
        from web_operation_agent.execution.list_order import OrdinalResolution, DeliveredListItem
        from web_operation_agent_yudao.executor.domain_toolpacks import YUDAO_DOMAIN_PACKS, format_domain_contract
        from web_operation_agent_yudao.executor.slim_loop import YudaoTurnExecutor

        # 1. Opt 1: _precheck_load_skill intercepts ambiguous /index create BEFORE loading Skill schema
        loop = object.__new__(YudaoTurnExecutor)
        loop._earlier_words = ()
        loop.goal_port = SimpleNamespace(data=None)
        loop.knowledge = SimpleNamespace(turn_targets=None)
        fake_writes = SimpleNamespace(
            catalog=lambda: [(
                SimpleNamespace(
                    skill_id="erp-warehouse-maintenance",
                    name="erp-warehouse-maintenance",
                    write_operations=("erp_warehouse_create", "erp_warehouse_update"),
                ),
                (SimpleNamespace(name="erp_warehouse_create"), SimpleNamespace(name="erp_warehouse_update")),
            )]
        )
        s_hub = SimpleNamespace(
            obs=SimpleNamespace(page_route="/index", url="http://localhost:40001/index", elements=()),
            message=SimpleNamespace(text="帮我新建一个仓库，名称叫「华南仓」，排序 10"),
            ledger=SimpleNamespace(append=lambda *a, **kw: None),
        )
        blocked = loop._precheck_load_skill(s_hub, fake_writes, "erp-warehouse-maintenance", {})
        self.assertIsInstance(blocked, LoopToolResult)
        self.assertEqual(blocked.state, "needs_input")
        self.assertEqual(blocked.error_code, "cross_module_ambiguous")
        self.assertEqual(len(blocked.input_options), 2)

        # Explicit ERP cue proceeds cleanly without blocking load_skill
        s_explicit = SimpleNamespace(
            obs=SimpleNamespace(page_route="/index", url="http://localhost:40001/index", elements=()),
            message=SimpleNamespace(text="帮我新建一个 ERP 仓库「华南仓」"),
            ledger=SimpleNamespace(append=lambda *a, **kw: None),
        )
        self.assertIsNone(loop._precheck_load_skill(s_explicit, fake_writes, "erp-warehouse-maintenance", {}))

        # 2. Opt 2: skills_only domain contracts have zero residual compiled-write names
        with patch.dict(os.environ, {"WOA_COMPILED_WRITES_MODE": "skills_only"}):
            for pack in YUDAO_DOMAIN_PACKS:
                rendered = format_domain_contract(pack, writes_enabled=True, docs=_sample_openapi())
                for legacy_tool in ("create_record", "update_record", "toggle_record_status", "assign_record_relations"):
                    self.assertNotIn(legacy_tool, rendered)

        # 3. Opt 3: _ordinal_wrong_row_target catches mismatched native edit form record_id
        loop._ctx = lambda: SimpleNamespace(
            ordinal_binding=SimpleNamespace(
                status="bound",
                resolved_position=1,
                item=DeliveredListItem(position=1, record_id="12", display="评论12"),
            )
        )
        bad_turn = {
            "submit_targets": {
                "dialog:form": {"kind": "form", "mode": "update", "record_id": "13"},
            }
        }
        self.assertEqual(loop._ordinal_wrong_row_target(bad_turn), ("12", "13"))
        good_turn = {
            "submit_targets": {
                "dialog:form": {"kind": "form", "mode": "update", "record_id": "12"},
            }
        }
        self.assertIsNone(loop._ordinal_wrong_row_target(good_turn))

    def test_stage1_r3_hub_read_then_write_oa_cues_required_labels_and_nonlist_highlight(self):
        from web_operation_agent.schemas import ElementRef, PageObservation
        from web_operation_agent_yudao.executor.page_prompts import _business_handoff_ready, page_text

        hub_obs = SimpleNamespace(page_route="/index", url="http://localhost:40001/index", elements=())

        # p51f-024: T1 ambiguous read followed by T2 pronoun update STILL checks sibling collision
        amb_follow = check_hub_cross_module_write_ambiguity(
            entity="crm/customer",
            is_create=False,
            target_name="青岛望川瑞宁电力技术有限责任公司",
            obs_or_route=hub_obs,
            current_request="把它的备注改成月结30天对账客户",
            earlier_requests=("查一下客户青岛望川瑞宁电力技术有限责任公司的联系方式和备注",),
            sibling_record_checker=lambda sib, _nm: sib == "erp/customer",
        )
        self.assertIsNotNone(amb_follow)
        self.assertEqual(len(amb_follow[1]), 2)
        # Once user clarifies module (or answers after a prior write turn), proceed cleanly
        self.assertIsNone(
            check_hub_cross_module_write_ambiguity(
                entity="crm/customer",
                is_create=False,
                target_name="青岛望川瑞宁电力技术有限责任公司",
                obs_or_route=hub_obs,
                current_request="选 CRM 客户管理",
                earlier_requests=(
                    "查一下客户青岛望川瑞宁电力技术有限责任公司的联系方式和备注",
                    "把它的备注改成月结30天对账客户",
                ),
                sibling_record_checker=lambda sib, _nm: sib == "erp/customer",
            )
        )

        # p51f-044: `重要通知公告` cues `oa` without asking
        self.assertEqual(resolve_prompt_module_clues("发条重要通知公告"), {"oa"})
        redir = check_hub_cross_module_write_ambiguity(
            entity="system/notice",
            is_create=True,
            supplied_keys={"title", "content", "type", "status"},
            obs_or_route=hub_obs,
            current_request="发条重要通知公告：周五系统维护",
        )
        self.assertIsNotNone(redir)
        self.assertEqual(redir[1], ())
        self.assertIn("oa/announcement", redir[0])

        # synthetic-p56c-005: exclusive ERP warehouse fees suppress hub homonym banner
        from web_operation_agent_yudao.executor.actor_knowledge import ActorKnowledge

        ak = ActorKnowledge(_StubClient(), _sample_openapi())
        sugg = ak.suggest("采购到货结算用的仓库，仓储费填 15，搬运费填 8，新建", page_route="/index")
        self.assertNotIn("【跨模块首页提示", sugg)

        # synthetic-p56c-004/012/015: required fields show `(必填)`, optional fields do not
        obs = PageObservation(
            1, 1, "https://synthetic.test/wms/warehouse", "Warehouse", [],
            [
                ElementRef("e1", "textbox", "", "input", 1, {"field_label": "仓库编号", "required": "true", "value": ""}),
                ElementRef("e2", "textbox", "", "input", 1, {"field_label": "备注", "value": ""}),
            ],
            content="[1]<input />\n[2]<input />",
        )
        rendered = page_text(obs, handoffs=SimpleNamespace(redact=lambda v: v))
        self.assertIn("仓库编号(必填)=(空)", rendered)
        self.assertIn("备注=(空)", rendered)
        self.assertNotIn("备注(必填)", rendered)

        # h1-046: non-list create/form route allows submit button highlight without list_target
        voucher_obs = PageObservation(
            1, 1, "https://synthetic.test/fms/voucher/create", "Create Voucher", [],
            [
                ElementRef("e1", "textbox", "", "input", 1, {"field_label": "摘要", "value": "差旅费"}),
                ElementRef("e2", "button", "保存", "button", 1, {}),
            ],
            page_route="/fms/voucher/create",
            render_state="ready",
            page_read=None,
            content="[1]<input />\n[2]<button>保存 />",
        )
        self.assertTrue(_business_handoff_ready(voucher_obs, voucher_obs.elements[1], "填一张记账凭证", list_target=False))

    def test_clean_flat_prompt_uses_on_demand_search_and_seamless_fallback(self):
        import os
        from unittest.mock import patch
        from web_operation_agent_yudao.executor.domain_toolpacks import active_domain_contract_block
        from web_operation_agent_yudao.executor.page_prompts import (
            YUDAO_WRITE_ROUTE_CAPABILITY,
            apply_write_route_capability,
            structured_write_routing_rules,
        )

        with patch.dict(os.environ, {"WOA_COMPILED_WRITES_MODE": "clean_flat"}):
            rules = structured_write_routing_rules(
                YUDAO_WRITE_ROUTE_CAPABILITY, ops_available=True, direct_skill_operations=True,
            )
            self.assertIn("立即无缝回退", rules)
            applied = apply_write_route_capability(
                "仅用写工具或表单",
                YUDAO_WRITE_ROUTE_CAPABILITY,
                native_submit=True,
                direct_skill_operations=True,
                ops_available=True,
            )
            self.assertIn("立即无缝回退", applied)
            docs = _sample_openapi()
            block = active_domain_contract_block(pinned_domains=("erp_wms",), docs=docs, prompt="创建仓库")
            self.assertIn("search_api", block)
            self.assertIn("wms/warehouse", block)
            self.assertNotIn("create_record[", block)


if __name__ == "__main__":
    unittest.main()
