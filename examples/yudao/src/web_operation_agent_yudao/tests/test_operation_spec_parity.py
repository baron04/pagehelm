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
        self.assertEqual(len(reg.dedicated_specs()), 56)
        self.assertEqual(len(reg.catalog_sha256), 64)
        for op_name in ("product_spu_update", "promotion_coupon_send", "system_user_update"):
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


if __name__ == "__main__":
    unittest.main()
