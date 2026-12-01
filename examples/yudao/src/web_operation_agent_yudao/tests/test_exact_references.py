"""An exact name-and-ID reference resolves through a fresh actor read, never a name alone."""
from copy import deepcopy
from dataclasses import replace
import unittest
from unittest.mock import patch

from web_operation_agent.goal.data import DataRefused
from web_operation_agent.goal.spec import GoalSpec
from web_operation_agent_yudao.goal_compat.goal import YudaoGoalData
from web_operation_agent_yudao.goal_compat.page_goals import NativePageGoalPort
from web_operation_agent_yudao.rules.ui_source import ListView, UiSource
from .test_goal import DOCS, CONTRACTS, _Client


class ExactReferenceTests(unittest.TestCase):
    def setUp(self):
        self.client = _Client()
        self.data = YudaoGoalData(self.client, deepcopy(DOCS), ui=UiSource(
            views={"crm/contract/index": ListView(columns=("name", "totalPrice"))},
            records={"/crm/contract": "/crm/contract/detail/{id}"}))
        self.port = NativePageGoalPort(self.data)
        self.path = "/crm/contract/detail/11"
        self.reference = "云帆企业版合同（ID=11）"

    def test_an_exact_reference_resolves_page_and_facts_without_a_list_read(self):
        spec = GoalSpec.from_json({"deliverables": [
            {"kind": "page", "entity": "crm/contract", "record": self.reference},
            {"kind": "fact", "entity": "crm/contract", "record": self.reference, "fields": ["合同金额"]}]})
        result = self.port.resolve(spec)
        self.assertEqual(self.path, result.deliverables[0].page.url)
        self.assertIn("29800", result.deliverables[1].facts[0].value.replace(",", ""))
        self.assertFalse(any(path == "crm/contract/page" for path, _params in self.client.calls))

    def test_duplicate_names_do_not_select_the_other_record(self):
        other = {**CONTRACTS[1][0], "id": 99, "totalPrice": 1.0}
        with patch.object(self.data, "_fetch", return_value=[CONTRACTS[1][0], other]):
            spec = GoalSpec.from_json({"deliverables": [
                {"kind": "page", "entity": "crm/contract", "record": self.reference}]})
            self.assertEqual(self.path, self.port.resolve(spec).deliverables[0].page.url)

    def test_exact_reference_requires_matching_name_and_id_from_fresh_actor_read(self):
        self.assertEqual((), self.data.find("crm/contract", "Other contract（ID=11）"))
        row = self.data.read("crm/contract", "11", ())
        with patch.object(self.data, "read", return_value=replace(row, id="12")):
            self.assertEqual((), self.data.find("crm/contract", self.reference))
        with patch.object(self.data, "read", side_effect=DataRefused("Read revoked", read_failed=True)):
            with self.assertRaises(DataRefused):
                self.data.find("crm/contract", self.reference)

