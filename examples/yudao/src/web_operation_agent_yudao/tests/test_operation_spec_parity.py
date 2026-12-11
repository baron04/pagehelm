"""Parity and single-source tests for Yudao OperationSpec declarations."""
from __future__ import annotations

import unittest

from web_operation_agent_yudao.writes.convention_catalog import (
    build_yudao_operation_specs,
    build_yudao_write_directory,
)


def _sample_openapi_docs() -> dict:
    return {
        "paths": {
            "/admin-api/demo/widget/create": {
                "post": {
                    "tags": ["管理后台 - 示例部件"],
                    "summary": "创建部件",
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/WidgetSaveReqVO"}
                            }
                        }
                    },
                    "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultLong"}}}}},
                }
            },
            "/admin-api/demo/widget/update": {
                "put": {
                    "tags": ["管理后台 - 示例部件"],
                    "summary": "更新部件",
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/WidgetSaveReqVO"}
                            }
                        }
                    },
                    "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultBoolean"}}}}},
                }
            },
            "/admin-api/demo/widget/get": {
                "get": {
                    "tags": ["管理后台 - 示例部件"],
                    "parameters": [{"name": "id", "in": "query", "required": True, "schema": {"type": "integer"}}],
                    "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/WidgetGetResp"}}}}},
                }
            },
            "/admin-api/demo/widget/page": {
                "get": {
                    "tags": ["管理后台 - 示例部件"],
                    "parameters": [
                        {"name": "name", "in": "query", "schema": {"type": "string"}},
                        {"name": "pageNo", "in": "query", "schema": {"type": "integer"}},
                        {"name": "pageSize", "in": "query", "schema": {"type": "integer"}},
                    ],
                    "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/WidgetPageResp"}}}}},
                }
            },
            "/admin-api/demo/widget/update-status": {
                "put": {
                    "tags": ["管理后台 - 示例部件"],
                    "summary": "更新部件状态",
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "required": ["id", "status"],
                                    "properties": {
                                        "id": {"type": "integer"},
                                        "status": {"type": "integer"},
                                    },
                                }
                            }
                        }
                    },
                    "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultBoolean"}}}}},
                }
            },
            "/admin-api/demo/secret-account/create": {
                "post": {
                    "tags": ["管理后台 - 敏感账号"],
                    "summary": "创建敏感账号",
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "required": ["username", "password"],
                                    "properties": {
                                        "username": {"type": "string", "description": "用户名"},
                                        "password": {"type": "string", "description": "密码"},
                                    },
                                }
                            }
                        }
                    },
                    "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/CommonResultLong"}}}}},
                }
            },
            "/admin-api/demo/secret-account/get": {
                "get": {
                    "tags": ["管理后台 - 敏感账号"],
                    "parameters": [{"name": "id", "in": "query", "required": True, "schema": {"type": "integer"}}],
                    "responses": {"200": {"content": {"*/*": {"schema": {"$ref": "#/components/schemas/WidgetGetResp"}}}}},
                }
            },
        },
        "components": {
            "schemas": {
                "CommonResultBoolean": {"type": "object", "properties": {"code": {"type": "integer"}, "data": {"type": "boolean"}}},
                "CommonResultLong": {"type": "object", "properties": {"code": {"type": "integer"}, "data": {"type": "integer"}}},
                "WidgetSaveReqVO": {
                    "type": "object",
                    "required": ["name"],
                    "properties": {
                        "id": {"type": "integer", "description": "编号"},
                        "name": {"type": "string", "description": "名称"},
                        "remark": {"type": "string", "description": "备注"},
                    },
                },
                "WidgetRespVO": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "integer", "description": "编号"},
                        "name": {"type": "string", "description": "名称"},
                        "remark": {"type": "string", "description": "备注"},
                        "status": {"type": "integer", "description": "状态"},
                    },
                },
                "WidgetGetResp": {
                    "type": "object",
                    "properties": {"code": {"type": "integer"}, "data": {"$ref": "#/components/schemas/WidgetRespVO"}},
                },
                "WidgetPageResp": {
                    "type": "object",
                    "properties": {
                        "code": {"type": "integer"},
                        "data": {
                            "type": "object",
                            "properties": {
                                "list": {"type": "array", "items": {"$ref": "#/components/schemas/WidgetRespVO"}},
                                "total": {"type": "integer"},
                            },
                        },
                    },
                },
            }
        },
    }


class YudaoOperationSpecTests(unittest.TestCase):
    def test_directory_is_projected_from_operation_specs(self):
        reg = build_yudao_operation_specs(docs={}, source=None, ui=None)
        directory = build_yudao_write_directory(docs={}, source=None, ui=None)
        self.assertEqual(directory, reg.to_directory_entries())
        self.assertEqual(len(reg.dedicated_specs()), 60)
        self.assertEqual(len(reg.catalog_sha256), 64)
        for op_name in (
            "product_spu_update", "promotion_coupon_send", "system_user_update",
            "wms_order_complete", "wms_receipt_order_create", "wms_shipment_order_create",
            "mes_work_order_create",
        ):
            self.assertIsNotNone(reg.get(op_name), f"missing {op_name} from OperationRegistry")

        from web_operation_agent_yudao.executor.domain_toolpacks import search_write_directory
        for query, expected_tool in (
            ("商品 SPU 修改", "product_spu_update"),
            ("发放优惠券", "promotion_coupon_send"),
            ("修改系统用户", "system_user_update"),
        ):
            hits = search_write_directory(query, docs={}, source=None, ui=None, limit=6)
            self.assertTrue(
                any(h.get("tool") == expected_tool for h in hits),
                f"{expected_tool} not found for query={query!r}: {[h.get('tool') for h in hits]}",
            )

        seckill = reg.get("promotion_seckill_activity_close")
        self.assertIsNotNone(seckill)
        assert seckill is not None
        self.assertTrue(bool(seckill.danger_reason({"target": "秒杀活动"})))

        erp_status = reg.get("erp_document_status")
        self.assertIsNotNone(erp_status)
        assert erp_status is not None
        self.assertTrue(bool(erp_status.danger_reason({"action": "反审批"})))
        self.assertEqual(erp_status.danger_reason({"action": "审批"}), "")

        cat_create = reg.get("product_category_create")
        self.assertIsNotNone(cat_create)
        assert cat_create is not None
        self.assertTrue(any("根节点" in h for h in cat_create.value_hints))

        plan_create = reg.get("crm_receivable_plan_create")
        self.assertIsNotNone(plan_create)
        assert plan_create is not None
        self.assertIn("回款", plan_create.not_for)

    def test_compiled_entries_exclusions_and_caching_parity(self):
        from web_operation_agent_yudao.writes import convention_catalog as cc

        docs = _sample_openapi_docs()
        doc_id = id(docs)

        def _cleanup_caches():
            with cc._CACHE_LOCK:
                for cache in (cc._COMPILED_SPECS_CACHE, cc._DOCS_OBJECT_CACHE, cc._OP_REGISTRY_CACHE, cc._WRITE_DIR_CACHE):
                    for key in [k for k in list(cache) if k and k[0] == doc_id]:
                        cache.pop(key, None)

        self.addCleanup(_cleanup_caches)
        reg = build_yudao_operation_specs(docs=docs, source=None, ui=None)
        directory = build_yudao_write_directory(docs=docs, source=None, ui=None)
        self.assertEqual(directory, reg.to_directory_entries())
        widget_specs = reg.for_entity("demo/widget")
        kinds = {s.kind for s in widget_specs}
        self.assertIn("compiled_create", kinds)
        self.assertIn("compiled_update", kinds)
        self.assertIn("compiled_status", kinds)
        excls = reg.exclusions_for_entity("demo/secret-account")
        self.assertEqual(len(excls), 1)
        self.assertEqual(excls[0].kind, "excluded_create")
        # Cache hit returns same registry instance
        self.assertIs(build_yudao_operation_specs(docs=docs, source=None, ui=None), reg)

    def test_operation_selector_hints_reads_index_zero_network(self):
        from types import SimpleNamespace as NS
        from web_operation_agent.goal.index import ApplicationIndex, IndexEntity, IndexPage
        from web_operation_agent_yudao.executor.slim_loop import YudaoLoopProcedures

        index = ApplicationIndex(
            entities=(IndexEntity("crm/customer", "客户", aliases=("客户管理",)),),
            pages=(IndexPage("/crm/customer", "客户列表", breadcrumb="CRM / 客户列表", entity="crm/customer"),),
        )

        def _boom(*_a, **_k):
            raise AssertionError("network method must not be called")

        procs = object.__new__(YudaoLoopProcedures)
        procs.goal_port = NS(data=NS(_index=index, _outline_index=None))
        procs.knowledge = NS(page_path=_boom, _load=_boom)
        aliases, routes = procs.operation_selector_hints()
        self.assertIn("客户", aliases["crm/customer"])
        self.assertIn("客户列表", aliases["crm/customer"])
        self.assertEqual(routes["/crm/customer"], ("crm/customer",))

    def test_find_operations_and_switch_domain_respect_read_only_and_draft_gates(self):
        from contextlib import nullcontext
        from types import SimpleNamespace as NS
        from web_operation_agent_yudao.executor.page_prompts import SlimTurnContext
        from web_operation_agent_yudao.executor.slim_loop import YudaoLoopProcedures, YudaoTurnExecutor
        from web_operation_agent_yudao.writes.write_intent import classify_write_intent

        # 1. read_only_question hides and refuses find_operations
        executor = object.__new__(YudaoTurnExecutor)
        executor.turn_context = SlimTurnContext(
            current_request="这个商机现在是什么状态",
            write_intent=classify_write_intent("这个商机现在是什么状态"),
        )
        executor._emit_check_fired = lambda *_a, **_k: None
        parent = YudaoTurnExecutor.__mro__[1]
        old_tools = parent._tools
        parent._tools = lambda self, turn: [
            {"function": {"name": n}} for n in ("find_record", "find_operations", "propose_operation", "finish")
        ]
        try:
            ro_tools = [t["function"]["name"] for t in executor._tools({"writes": NS(available_definitions=lambda: ())})]
            self.assertNotIn("find_operations", ro_tools)
            self.assertNotIn("propose_operation", ro_tools)
        finally:
            parent._tools = old_tools
        ro_res = executor._invoke_tool(NS(obs=None), "find_operations", {"query": "商机"}, {"writes": NS(available_definitions=lambda: ())})
        self.assertEqual((ro_res.state, ro_res.error_code), ("refused", "read_only_question"))

        # 2. switch_domain omits domain write notes on read_only_question and draft_only turns
        procs = object.__new__(YudaoLoopProcedures)
        procs.writes_enabled = True
        procs.knowledge = NS()
        procs.goal_port = NS(data=NS())
        procs._note = lambda *_a, **_k: None
        s_ro = NS(operation=NS(principal=NS(scopes=("yudao.read", "yudao.write"))), measure=lambda _k: nullcontext(), progress=lambda _f: None)

        procs.turn_context = SlimTurnContext(current_request="这个合同现在是什么状态", write_intent=classify_write_intent("这个合同现在是什么状态"))
        sw_ro = procs._tool(s_ro, "switch_domain", {"domain": "crm"}, {})
        self.assertEqual(sw_ro.state, "completed")
        self.assertNotIn("create_record", sw_ro.feedback)

        procs.turn_context = SlimTurnContext(current_request="先预填回款表单，不提交", write_intent=classify_write_intent("先预填回款表单，不提交"))
        sw_draft = procs._tool(s_ro, "switch_domain", {"domain": "crm"}, {})
        self.assertEqual(sw_draft.state, "completed")
        self.assertNotIn("create_record", sw_draft.feedback)


if __name__ == "__main__":
    unittest.main()
