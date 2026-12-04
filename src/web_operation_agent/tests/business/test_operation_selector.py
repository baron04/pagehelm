"""Tests for application-neutral pure operation selector and find_operations."""
from __future__ import annotations

import unittest

from web_operation_agent.business.operation_selector import find_operations, select_operations
from web_operation_agent.business.operation_spec import (
    OperationExclusionSpec,
    OperationRegistry,
    OperationSpec,
)


def _build_large_registry() -> OperationRegistry:
    dedicated = tuple(
        OperationSpec(
            name=f"mod{i}_item_create",
            entity=f"mod{i}/item",
            label=f"模块{i}条目新建",
            kind="dedicated_create",
            required=("name",),
        )
        for i in range(15)
    ) + (
        OperationSpec(
            name="sales_contact_update",
            entity="sales/contact",
            entities=("sales/contact-detail",),
            related_entities=("sales/account",),
            label="联系人修改",
            kind="dedicated_update",
            required=("target", "changes"),
            use_when="修改既有联系人资料",
        ),
        OperationSpec(
            name="catalog_brand_create",
            entity="catalog/brand",
            label="商品品牌新建",
            kind="dedicated_create",
            required=("name",),
        ),
    )
    direct = tuple(
        OperationSpec(
            name="update_record",
            entity=f"ent{i}/rec",
            label=f"实体{i}记录",
            kind="compiled_update",
            mode="direct",
        )
        for i in range(10)
    ) + (
        OperationSpec(
            name="create_record",
            entity="staff/profile",
            label="员工档案",
            kind="compiled_create",
            mode="direct",
            required=("name",),
            field_labels=("招聘人数(headcount)", "紧急程度(urgency)"),
        ),
    )
    exclusions = (
        OperationExclusionSpec(
            entity="auth/credential",
            label="账号凭证新增 (auth/credential)",
            reason="含受限字段禁止直建",
        ),
    )
    return OperationRegistry(dedicated + direct, exclusions)


class OperationSelectorTests(unittest.TestCase):
    def test_empty_registry_and_small_app_all_shown(self):
        empty = OperationRegistry()
        sel_empty = select_operations(empty, page_route="/", prompt="anything")
        self.assertTrue(sel_empty.all_shown)
        self.assertEqual(sel_empty.dedicated, ())
        self.assertEqual(sel_empty.direct_entities, ())

        reg = OperationRegistry(
            (
                OperationSpec(
                    name="alpha_create",
                    entity="alpha",
                    entities=("alpha_ext",),
                    related_entities=("beta",),
                    label="Alpha Create",
                    kind="dedicated_create",
                ),
                OperationSpec(name="beta_create", entity="beta", label="Beta Create", kind="dedicated_create"),
                OperationSpec(name="update_record", entity="alpha", label="Alpha Update", kind="compiled_update", mode="direct"),
            ),
            (OperationExclusionSpec(entity="admins", label="Admins", reason="restricted"),),
        )
        sel = select_operations(reg, page_route="/", prompt="hello")
        self.assertTrue(sel.all_shown)
        self.assertEqual(len(sel.dedicated), 2)
        self.assertIn("alpha_ext", sel.selected_entities)
        self.assertIn("beta", sel.selected_entities)

        # find_operations on a small registry must STILL filter & rank rather than returning all_shown
        found_beta = find_operations(reg, "Beta")
        self.assertFalse(found_beta.all_shown)
        self.assertEqual(found_beta.dedicated[0].name, "beta_create")
        found_none = find_operations(reg, "nonexistent_xyz_token")
        self.assertEqual(found_none.dedicated, ())
        self.assertEqual(found_none.direct_entities, ())

    def test_slotting_caps_and_free_exclusions(self):
        # 15 dedicated ops all matching "条目" + 10 direct entities all matching "记录"
        reg = _build_large_registry()
        sel = select_operations(
            reg,
            page_route="/index",
            prompt="修改模块条目、实体记录、新建账号凭证",
            max_dedicated=12,
            max_direct_entities=8,
        )
        self.assertFalse(sel.all_shown)
        self.assertEqual(len(sel.dedicated), 12)
        self.assertEqual(len(sel.direct_entities), 8)
        # Exclusion stays included even when both dedicated (12) and direct (8) budgets are full
        self.assertEqual([e.entity for e in sel.exclusions], ["auth/credential"])

    def test_prior_operations_and_no_direct_tool_poisoning(self):
        reg = _build_large_registry()
        # Dedicated prior op boosts itself strongly
        sel_ded = select_operations(reg, page_route="/index", prompt="确认", prior_operations=("catalog_brand_create",))
        self.assertEqual(sel_ded.dedicated[0].name, "catalog_brand_create")

        # Shared direct tool name in prior_operations must NOT poison all direct entities
        sel_dir = select_operations(reg, page_route="/index", prompt="确认", prior_operations=("update_record",))
        self.assertEqual(sel_dir.direct_entities, ())

    def test_exclusion_or_direct_only_match_does_not_leak_dedicated_fallback(self):
        reg = _build_large_registry()
        sel_excl = select_operations(reg, page_route="/index", prompt="新建账号凭证 auth/credential")
        self.assertEqual([e.entity for e in sel_excl.exclusions], ["auth/credential"])
        self.assertEqual(sel_excl.dedicated, ())

        sel_disc = select_operations(reg, page_route="/index", prompt="帮我录入", discovered_entities=("staff/profile",))
        self.assertEqual(sel_disc.direct_entity_names(), ("staff/profile",))
        self.assertEqual(sel_disc.dedicated, ())

    def test_route_normalization_aliases_field_labels_and_multi_turn(self):
        reg = _build_large_registry()
        # Hash route with query params & numeric ID + route_to_entities without leading slash
        sel_route = select_operations(
            reg,
            page_route="https://app.test/#/sales/contact/123?tab=info",
            prompt="更新",
            route_to_entities={"sales/contact": ("sales/contact",)},
        )
        self.assertEqual(sel_route.dedicated[0].name, "sales_contact_update")

        # Case-insensitive entity_aliases & field_labels match
        sel_fl = select_operations(
            reg,
            page_route="/index",
            prompt="招聘人数改成4人，紧急程度调成高",
            entity_aliases={"STAFF/PROFILE": ("人才库",)},
        )
        self.assertIn("staff/profile", sel_fl.direct_entity_names())

        # Multi-turn recency decay with empty strings filtered out
        sel_mt = select_operations(
            reg,
            page_route="/index",
            prompt="就改第一个",
            earlier_requests=("", "新建商品品牌", "帮我修改联系人张伟的手机号", "   "),
        )
        self.assertEqual(sel_mt.dedicated[0].name, "sales_contact_update")
        self.assertIn("catalog_brand_create", sel_mt.operation_names())

    def test_direct_entity_case_normalization_and_find_operations_unmatched(self):
        reg = OperationRegistry(
            (
                OperationSpec(name="create_record", entity="Items/Part", label="Part", kind="compiled_create", mode="direct"),
                OperationSpec(name="update_record", entity="items/part", label="Part", kind="compiled_update", mode="direct"),
            )
        )
        sel = select_operations(reg, page_route="/items/part", prompt="part")
        self.assertEqual(len(sel.direct_entities), 1)
        self.assertEqual(len(sel.direct_entities[0][1]), 2)

        large = _build_large_registry()
        self.assertEqual(find_operations(large, "完全不存在的词xyz").dedicated, ())
        self.assertEqual(find_operations(large, "").dedicated, ())


if __name__ == "__main__":
    unittest.main()
