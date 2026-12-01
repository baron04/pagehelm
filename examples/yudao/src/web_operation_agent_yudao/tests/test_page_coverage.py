"""The coverage report walks every page menu the account may open, mapped or not."""
from copy import deepcopy
import unittest

from web_operation_agent_yudao.goal_compat.goal import YudaoGoalData
from web_operation_agent_yudao.rules.coverage import _leaves, page_coverage
from web_operation_agent_yudao.rules.ui_source import UiSource
from .test_goal import DOCS, MENUS, _Client


class PageCoverageTests(unittest.TestCase):
    def test_leaves_are_page_menus_with_their_crumbs_and_path_words(self):
        leaves = [(menu["component"], here) for menu, here in _leaves(MENUS)]
        self.assertIn(("erp/purchase/supplier/index",
                       (("ERP 系统", "采购管理", "供应商信息"), ("erp", "purchase", "supplier"))), leaves)
        self.assertNotIn("https://example.com", [menu.get("path") for menu, _ in _leaves(MENUS)])
        self.assertEqual(len(leaves), 5)

    def test_every_page_is_reported_and_unmapped_pages_say_why(self):
        client = _Client()
        doc = page_coverage(client, deepcopy(DOCS), UiSource(), YudaoGoalData(client, deepcopy(DOCS)))
        paths = {row["path"]: row for row in doc["pages"]}
        self.assertEqual(set(paths), {"/crm/contract", "/crm/customer", "/crm/customer/pool",
                                      "/erp/purchase/supplier", "/bpm/task/my"})
        self.assertEqual(paths["/crm/contract"]["entity"], "crm/contract")
        for row in doc["pages"]:
            if not row["entity"]:
                self.assertTrue(row["source"] and row["name_words"], row)
        only_crm = page_coverage(client, deepcopy(DOCS), UiSource(), YudaoGoalData(client, deepcopy(DOCS)),
                                 modules=("crm",))
        self.assertEqual({row["module"] for row in only_crm["pages"]}, {"crm"})


if __name__ == "__main__":
    unittest.main()
