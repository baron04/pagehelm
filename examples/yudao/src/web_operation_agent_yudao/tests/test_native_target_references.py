"""Ambiguity choices round-trip to the exact native prepare target over a synthetic API."""
from copy import deepcopy
import unittest

from web_operation_agent.business.errors import BusinessToolReferenceError
from web_operation_agent_yudao.goal_compat.goal import YudaoGoalData
from web_operation_agent_yudao.goal_compat.page_goals import NativePageGoalPort
from web_operation_agent_yudao.rules.ui_source import UiSource
from web_operation_agent_yudao.writes.writes import native_tools
from .test_goal import DOCS, _Client
from .test_native_writes import context


class _Records(_Client):
    def __init__(self, *, name="合成联系人", owners=("客户A", "客户B")):
        super().__init__()
        self.records = [{"id": identifier, "name": name, "customerName": owner,
                         "customerId": 5, "ownerUserId": 9, "contactLastTime": None}
                        for identifier, owner in zip((11, 13), owners)]

    def get(self, path, **params):
        if path == "system/auth/get-permission-info":
            return {**super().get(path, **params), "user": {"id": 9}, "roles": []}
        if path == "crm/permission/list":
            return [{"userId": 9, "level": 1}]
        if path == "system/dict-data/simple-list":
            return [{"dictType": "crm_follow_up_type", "label": "电话", "value": "1"}]
        if path == "crm/contract/page":
            rows = [r for r in self.records if not params.get("name") or params["name"] in r["name"]]
            return {"list": deepcopy(rows), "total": len(rows)}
        if path == "crm/contract/get":
            return deepcopy(next((r for r in self.records if r["id"] == int(params["id"])), None))
        return super().get(path, **params)


class NativeTargetReferenceTests(unittest.TestCase):
    def setup_records(self, **kwargs):
        self.client = _Records(**kwargs)
        self.data = YudaoGoalData(self.client, deepcopy(DOCS), ui=UiSource(
            records={"/crm/contract": "/crm/contract/detail/{id}"}))
        self.port = NativePageGoalPort(self.data)
        self.tools = native_tools(self.client, self.data)

    def prepare(self, reference):
        return self.tools.prepare_mutation("crm_follow_up_create", {
            "entity": "crm/contract", "target": reference, "type": "电话",
            "content": "合成跟进正文", "nextTime": "2026-10-12 10:00:00"}, context=context())

    def choices(self, name):
        """The exact names the application offers back when a bare name is ambiguous."""
        with self.assertRaises(BusinessToolReferenceError) as error:
            self.prepare(name)
        return error.exception.choices

    def test_owner_choices_round_trip_to_the_exact_native_prepare_target(self):
        self.setup_records()
        choices = self.choices("合成联系人")
        self.assertEqual(choices, ("合成联系人（客户A）", "合成联系人（客户B）"))
        self.assertEqual([self.prepare(c).args["body"]["bizId"] for c in choices], [11, 13])

    def test_identical_names_and_owners_keep_id_suffixes_and_original_names(self):
        self.setup_records(owners=("同名客户", "同名客户"))
        choices = self.choices("合成联系人")
        self.assertEqual(choices, ("合成联系人（同名客户；ID=11）", "合成联系人（同名客户；ID=13）"))
        self.assertEqual([self.prepare(c).args["body"]["bizId"] for c in choices], [11, 13])

    def test_parentheses_in_record_and_owner_names_survive_native_name_recheck(self):
        self.setup_records(name="合成（开发）部", owners=("客户（集团）", "客户（集团）"))
        choices = self.choices("合成（开发）部")
        self.assertEqual(len(choices), 2)
        for choice, identifier in zip(choices, (11, 13)):
            self.assertEqual(self.data.find("crm/contract", choice)[0].name, "合成（开发）部")
            self.assertEqual(self.prepare(choice).args["body"]["bizId"], identifier)

    def test_bare_ambiguous_name_returns_current_choices_without_preparing_a_write(self):
        self.setup_records()
        with self.assertRaises(BusinessToolReferenceError) as error:
            self.prepare("合成联系人")
        self.assertEqual(error.exception.choices, ("合成联系人（客户A）", "合成联系人（客户B）"))


if __name__ == "__main__":
    unittest.main()
