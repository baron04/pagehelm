"""Consolidated Yudao native reference contracts: exact references, follow-up relations/targets, native tabs, target references, record access, and record sections."""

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
from unittest import TestCase
from web_operation_agent.business.errors import (BusinessToolPermissionError,
    BusinessToolRequestError, BusinessMutationIndeterminate)
from web_operation_agent_yudao.tests.test_native_writes import Client, Data, context
from web_operation_agent_yudao.writes.writes import native_tools
import copy
import json
import time
from web_operation_agent.business.errors import BusinessMutationIndeterminate, BusinessToolContractError
from web_operation_agent.schemas import ElementRef, PageObservation
from web_operation_agent_yudao.writes.native_tabs import NativeTabPolicy
from web_operation_agent.business.errors import BusinessToolReferenceError
from web_operation_agent_yudao.rules.ui_source import UiSource
from .test_goal import DOCS, _Client
from .test_native_writes import context
from web_operation_agent.business.errors import BusinessToolContractError
from web_operation_agent_yudao.reads.client import contact_can_edit, customer_can_edit
from pathlib import Path
import tempfile
from web_operation_agent_yudao.tests.test_goal import _Client, DOCS

# --- test_exact_references.py ---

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

# --- test_follow_up_relations.py ---

class FollowUpRelations(TestCase):
    def setUp(self):
        self.client = Client()
        self.client.records[("crm/contact", 11)] = {"id": 11, "name": "合成第二联系人", "contactNextTime": 1}
        self.client.records[("crm/business", 40)] = {"id": 40, "name": "合成商机", "contactNextTime": 2}
        self.data = Data(self.client)
        self.tools = native_tools(self.client, self.data)
        self.inputs = {"entity": "crm/customer", "target": "合成星河", "type": "电话",
            "content": "合成关联记录", "nextTime": "2026-10-13 10:00:00",
            "contacts": ["合成第二联系人", "林舟"], "businesses": ["合成商机"]}

    def test_full_sets_and_every_linked_effect_are_approved_and_verified(self):
        spec = self.tools.prepare_mutation("crm_follow_up_create", self.inputs, context=context())
        expected = self.tools.get("crm_follow_up_create").effect_contract.project_inputs(self.inputs)
        spec.effect_projection.require(expected)
        self.assertEqual(spec.args["body"]["contactIds"], [11, 10])
        self.assertEqual(spec.args["body"]["businessIds"], [40])
        self.assertIn("related_follow_up", spec.effect_projection.required_receipts)
        self.assertTrue(any("合成第二联系人" in d.text and "林舟" in d.text for d in spec.details))
        receipt = self.tools.execute_mutation("crm_follow_up_create", spec.args, context=context())
        spec.effect_projection.require_receipt(receipt.content)
        self.assertEqual(len(self.client.writes), 1)
        for entity, id in (("crm/contact", 10), ("crm/contact", 11), ("crm/business", 40)):
            self.assertEqual(self.client.records[(entity, id)]["contactNextTime"], spec.args["body"]["nextTime"])
        self.assertEqual(self.data.invalidated[-1], frozenset({"crm/customer", "crm/contact", "crm/business"}))

    def test_unknown_or_duplicate_member_does_not_prepare_a_smaller_set(self):
        for members in (["林舟", "不存在的合成联系人"], ["林舟", "林舟"]):
            with self.subTest(members=members), self.assertRaises(BusinessToolRequestError):
                self.tools.prepare_mutation("crm_follow_up_create", {**self.inputs, "contacts": members}, context=context())
        self.assertEqual(self.client.writes, [])

    def test_read_permission_does_not_allow_linked_write(self):
        original = self.client.get
        def read_only(path, **params):
            return [{"userId": 9, "level": 2}] if path == "crm/permission/list" else original(path, **params)
        with patch.object(self.client, "get", side_effect=read_only), self.assertRaises(BusinessToolPermissionError):
            self.tools.prepare_mutation("crm_follow_up_create", self.inputs, context=context())
        self.assertEqual(self.client.writes, [])

    def test_permission_revocation_after_approval_prevents_dispatch(self):
        spec = self.tools.prepare_mutation("crm_follow_up_create", self.inputs, context=context())
        original = self.client.get
        def revoked(path, **params):
            return [] if path == "crm/permission/list" else original(path, **params)
        with patch.object(self.client, "get", side_effect=revoked), self.assertRaises(BusinessToolPermissionError):
            self.tools.execute_mutation("crm_follow_up_create", spec.args, context=context())
        self.assertEqual(self.client.writes, [])

    def test_missing_linked_postcondition_remains_indeterminate_after_one_write(self):
        spec = self.tools.prepare_mutation("crm_follow_up_create", self.inputs, context=context())
        original = self.client.write_once
        def partial(*args, **kwargs):
            result = original(*args, **kwargs)
            self.client.records[("crm/contact", 11)]["contactNextTime"] = 1
            return result
        with patch.object(self.client, "write_once", side_effect=partial), self.assertRaises(BusinessMutationIndeterminate):
            self.tools.execute_mutation("crm_follow_up_create", spec.args, context=context())
        self.assertEqual(len(self.client.writes), 1)

# --- test_follow_up_targets.py ---

# Independent native shapes; contract intentionally has no next time or content.
TARGET_FIELDS = {
    "crm/customer": ("contactLastTime", "contactNextTime", "contactLastContent", "followUpStatus"),
    "crm/clue": ("contactLastTime", "contactNextTime", "contactLastContent", "followUpStatus"),
    "crm/contact": ("contactLastTime", "contactNextTime", "contactLastContent"),
    "crm/business": ("contactLastTime", "contactNextTime", "followUpStatus"),
    "crm/contract": ("contactLastTime",),
}


class FollowUpTargetTests(unittest.TestCase):
    def target(self, entity):
        client = Client()
        client.records[(entity, 70)] = {"id": 70, "name": "合成主对象", **{
            field: False if field == "followUpStatus" else None for field in TARGET_FIELDS[entity]}}
        tools = native_tools(client, Data(client))
        values = {"entity": entity, "target": "合成主对象", "type": "电话",
                  "content": "完整正文\n第二行", "nextTime": "2026-10-20 10:00:00"}
        return client, tools, values

    def test_all_five_native_shapes_use_exact_approved_and_verified_effects(self):
        for entity, fields in TARGET_FIELDS.items():
            with self.subTest(entity=entity):
                client, tools, values = self.target(entity)
                spec = tools.prepare_mutation("crm_follow_up_create", values, context=context())
                main = json.loads(spec.effect_projection.derived_json)["main_follow_up"]
                self.assertEqual(set(main), set(fields))
                self.assertEqual(main["contactLastTime"], "application_execution_time")
                if "contactNextTime" in fields:
                    self.assertEqual(main["contactNextTime"], spec.args["body"]["nextTime"])
                if "contactLastContent" in fields:
                    self.assertEqual(main["contactLastContent"], values["content"])
                text = next(d.text for d in spec.details if d.label == "主对象跟进信息")
                self.assertEqual("标记已跟进" in text, "followUpStatus" in fields)
                self.assertEqual("最近跟进内容" in text, "contactLastContent" in fields)
                self.assertEqual("下次联系时间" in text, "contactNextTime" in fields)
                receipt = tools.execute_mutation("crm_follow_up_create", spec.args, context=context())
                spec.effect_projection.require_receipt(receipt.content)
                self.assertEqual(len(client.writes), 1)
                self.assertEqual(set(client.records[(entity, 70)]), {"id", "name", *fields})

    def test_unobservable_required_effect_refuses_before_approval_or_dispatch(self):
        for entity, fields in TARGET_FIELDS.items():
            for field in fields:
                with self.subTest(entity=entity, field=field):
                    client, tools, values = self.target(entity)
                    del client.records[(entity, 70)][field]
                    with self.assertRaises(BusinessToolContractError):
                        tools.prepare_mutation("crm_follow_up_create", values, context=context())
                    self.assertEqual(client.writes, [])

    def test_loss_of_readable_effect_after_approval_still_prevents_dispatch(self):
        client, tools, values = self.target("crm/contact")
        spec = tools.prepare_mutation("crm_follow_up_create", values, context=context())
        del client.records[("crm/contact", 70)]["contactLastContent"]
        with self.assertRaises(BusinessToolContractError):
            tools.execute_mutation("crm_follow_up_create", spec.args, context=context())
        self.assertEqual(client.writes, [])

    def test_missing_written_effect_or_stale_timestamp_remains_indeterminate(self):
        for entity, fields in TARGET_FIELDS.items():
            for field in fields:
                with self.subTest(entity=entity, field=field):
                    client, tools, values = self.target(entity)
                    spec = tools.prepare_mutation("crm_follow_up_create", values, context=context())
                    original = client.write_once
                    def incomplete(*args, **kwargs):
                        record = original(*args, **kwargs)
                        client.records[(entity, 70)][field] = (
                            int(time.time() * 1000) - 60000 if field == "contactLastTime" else None)
                        return record
                    with patch.object(client, "write_once", side_effect=incomplete):
                        with self.assertRaises(BusinessMutationIndeterminate):
                            tools.execute_mutation("crm_follow_up_create", spec.args, context=context())
                    self.assertEqual(len(client.writes), 1)

    def test_boolean_status_is_not_confirmed_by_an_integer(self):
        client, tools, values = self.target("crm/customer")
        spec = tools.prepare_mutation("crm_follow_up_create", values, context=context())
        original = client.get
        def wrong_type(path, **params):
            row = copy.deepcopy(original(path, **params))
            if path == "crm/customer/get":
                row["followUpStatus"] = 1
            return row
        with patch.object(client, "get", side_effect=wrong_type):
            with self.assertRaises(BusinessMutationIndeterminate):
                tools.execute_mutation("crm_follow_up_create", spec.args, context=context())
        self.assertEqual(len(client.writes), 1)

# --- test_native_tabs.py ---

class NativeTabPolicyTests(unittest.TestCase):
    def test_only_enabled_native_tabs_on_deployed_record_routes_are_allowed(self):
        policy = NativeTabPolicy(("/crm/customer/detail/{id}",))
        page = PageObservation(schema_version=1, epoch=1,
            url="https://fixture.test/crm/customer/detail/1", title="Customer",
            landmarks=[], elements=[], content="Synthetic customer", render_state="ready",
            record_route="/crm/customer/detail/1")
        tab = ElementRef(ref="e1", role="tab", name="回款", tag="div", epoch=1,
                         attrs={"id": "tab-payments", "aria-controls": "pane-payments"})
        self.assertEqual(policy.decide(page, tab), "")
        from dataclasses import replace
        self.assertTrue(policy.decide(page, replace(tab, role="button", name="确定")))
        self.assertTrue(policy.decide(page, replace(tab, attrs={"aria-disabled": "true"})))
        self.assertTrue(policy.decide(page, replace(tab, attrs={})))
        self.assertTrue(policy.decide(replace(page, record_route="/crm/customer/detail/2"), tab))
        self.assertTrue(policy.decide(replace(page, render_state="blocked"), tab))
        page.url = "https://fixture.test/crm/customer"
        self.assertTrue(policy.decide(page, tab))

    def test_list_tab_needs_current_actor_route_and_applied_list_read(self):
        policy = NativeTabPolicy((), ("/crm/customer",))
        read = {"path": "/admin-api/crm/customer/page", "query_digest": "a" * 64,
                "query_fields": {}, "revision": 1, "page": 1, "page_size": 10,
                "total": 20, "rows": 10}
        tab = ElementRef("e1", "tab", "我参与的", "div", 1,
                         {"id": "tab-2", "aria-controls": "pane-2"})
        page = PageObservation(1, 1, "https://fixture.test/crm/customer", "Customer", [], [tab],
            render_state="ready", page_route="/crm/customer", page_read=read,
            page_query={"path": read["path"], "parameters": {"sceneType": "1"}})
        self.assertEqual(policy.decide(page, tab), "")
        for changed in (replace(page, page_route="/crm/other"), replace(page, page_read=None),
                        replace(page, page_query=None), replace(page, record_route="/crm/customer"),
                        replace(page, page_query={"path": "/admin-api/other/page", "parameters": {}}),
                        replace(page, render_state="pending")):
            with self.subTest(changed=changed):
                self.assertTrue(policy.decide(changed, tab))
        self.assertTrue(NativeTabPolicy((), ()).decide(page, tab))
        self.assertTrue(policy.decide(page, replace(tab, attrs={**tab.attrs, "aria-disabled": "true"})))


class NativeNavigationTests(unittest.TestCase):
    def test_actor_catalog_and_fresh_default_menu_facts_are_both_required(self):
        from dataclasses import replace
        from web_operation_agent.goal.index import ApplicationIndex, IndexPage
        from web_operation_agent_yudao.writes.native_tabs import NativeNavigationPolicy
        index = ApplicationIndex((), (IndexPage('/crm/customer', '客户', 'CRM / 客户'),))
        policy = NativeNavigationPolicy('https://fixture.test', lambda: index)
        item = ElementRef(ref='e1',role='menuitem',name='客户',tag='li',epoch=1,
            attrs={'navigation_kind':'page','navigation_path':'/crm/customer','href':'/crm/customer'})
        page = PageObservation(schema_version=1,epoch=1,url='https://fixture.test/index',title='',
            landmarks=[],elements=[item],content='',render_state='ready',page_route='/index')
        self.assertEqual(policy.decide(page,item),'')
        branch = replace(item,attrs={'navigation_kind':'branch','navigation_path':'/crm'})
        self.assertEqual(policy.decide(replace(page,elements=[branch]),branch),'')
        for changed in (replace(page,render_state='pending'),replace(page,page_route='/other'),
                        replace(page,url='https://foreign.test/index'),replace(page,elements=[])):
            self.assertTrue(policy.decide(changed,item))
        for path in ('/system/user','//foreign.test/a','/crm/../system/user','/crm/customer?delete=1',
                     '/crm/%63ustomer','/'):
            changed = replace(item,attrs={**item.attrs,'navigation_path':path,'href':path})
            self.assertTrue(policy.decide(replace(page,elements=[changed]),changed))
        self.assertTrue(policy.decide(page, replace(item,epoch=2)))
        for changed in (replace(item,role='button'),
            replace(item,attrs={**item.attrs,'form_scope':'dialog:save'}),
            replace(item,attrs={**item.attrs,'disabled':'true'}),
            replace(item,attrs={**item.attrs,'href':'/other'})):
            self.assertTrue(policy.decide(replace(page,elements=[changed]),changed))

    def test_native_navigation_is_not_a_host_option(self):
        from web_operation_agent_yudao.host.native_server import YudaoHostConfig
        from pathlib import Path
        with self.assertRaises(TypeError):
            YudaoHostConfig('http://fixture.test','http://fixture.test',Path('/tmp/unused'),native_navigation=True)


if __name__ == "__main__": unittest.main()

# --- test_native_target_references.py ---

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

# --- test_record_access.py ---

class CrmRecordAccessTests(unittest.TestCase):
    def test_exact_record_actor_level_and_global_permission_are_all_required(self):
        identity = {"permissions":["crm:customer:update"]}
        row = {"bizType":2,"bizId":7,"userId":1,"level":1}
        self.assertTrue(customer_can_edit(identity,[row],"7","1"))
        self.assertTrue(customer_can_edit({"permissions":["*:*:*"]},[{**row,"level":3}],"7","1"))
        for change in ({"bizType":1},{"bizType":True},{"bizId":8},{"userId":2},
                       {"level":2},{"level":True}):
            with self.subTest(change=change):
                self.assertFalse(customer_can_edit(identity,[{**row,**change}],"7","1"))
        self.assertFalse(customer_can_edit({"permissions":[]},[row],"7","1"))
        self.assertFalse(customer_can_edit(identity,[],"7","1"))
        contact = {"bizType":3,"bizId":8,"userId":1,"level":3}
        self.assertTrue(contact_can_edit({"permissions":["crm:contact:update"]},[contact],"8","1"))
        self.assertFalse(contact_can_edit(identity,[contact],"8","1"))
        self.assertFalse(contact_can_edit({"permissions":["crm:contact:update"]},[row],"8","1"))

    def test_unavailable_or_malformed_permissions_are_not_a_denial_fact(self):
        for identity, team in ((None,[]),({},[]),({"permissions":"*:*:*"},[]),
                               ({"permissions":[]},{}),({"permissions":[]},[None])):
            with self.subTest(identity=identity,team=team), self.assertRaises(BusinessToolContractError):
                customer_can_edit(identity,team,"7","1")

    def test_navigation_feedback_reads_live_permission_under_exact_actor(self):
        import time
        from types import SimpleNamespace
        from unittest.mock import patch
        from web_operation_agent.state.identity import OperationContext, PrincipalContext
        from web_operation_agent.business.errors import BusinessToolIdentityError, BusinessToolUnavailableError
        from web_operation_agent_yudao.reads.client import YudaoClient
        from web_operation_agent_yudao.reads.bound_data_reads import turn_actor_reads
        from web_operation_agent_yudao.executor.page_prompts import SlimTurnContext
        from web_operation_agent_yudao.executor.slim_loop import YudaoLoopProcedures
        from web_operation_agent_yudao.writes.write_intent import classify_write_intent
        client = YudaoClient.for_token('http://synthetic.invalid', 'synthetic-token', '1')
        now = int(time.time()*1000)
        principal = PrincipalContext(1,'yudao','1','10','1','delegation',now-100,now+60000,('yudao.read',))
        operation = OperationContext.create(principal,session_id='s',turn_id='t',operation_id='access',deadline_ms=now+30000)
        context = SimpleNamespace(operation=operation,page=SimpleNamespace(checkpoint=lambda:None))
        owner = YudaoLoopProcedures(SimpleNamespace(client=client),SimpleNamespace(data=SimpleNamespace(_client=client)),'http://synthetic.invalid')
        row = {'bizType':2,'bizId':7,'userId':2,'level':3}
        identity = {'user':{'id':1,'deptId':10},'permissions':['crm:customer:update']}
        requests=[]
        def request(method,path,**kwargs):
            requests.append((method,path,kwargs.get('params')))
            return 0,{'code':0,'data':identity if path=='system/auth/get-permission-info' else [row]}
        with patch.object(client,'_request',side_effect=request),turn_actor_reads(client):
            denied = owner._record_access(context,'/crm/customer/detail/7')
            self.assertIn('没有此客户记录本身的编辑权限',denied)
            self.assertIn('不代表其联系人不能修改',denied)
            self.assertIn(('GET','crm/permission/list',{'bizType':2,'bizId':'7'}),requests)
            row['userId']=1
            self.assertIn('有此客户记录本身的编辑资格',owner._record_access(context,'/crm/customer/detail/7'))
            count = len(requests)
            owner.turn_context = SlimTurnContext(current_request='把晶华电子的联系人手机号换成新的')
            try:
                self.assertEqual('',owner._record_access(context,'/crm/customer/detail/7'))
                self.assertEqual(count,len(requests))
            finally:
                owner.turn_context = SlimTurnContext()
            row.update({'bizType':3,'bizId':8})
            identity['permissions']=['crm:contact:update']
            count = len(requests)
            self.assertEqual('',owner._record_access(context,'/crm/contact/detail/8'))
            self.assertEqual(count,len(requests))
            owner.turn_context = SlimTurnContext(write_intent=classify_write_intent('把联系人手机换成新的'))
            try:
                self.assertIn('有此联系人记录本身的编辑资格',
                              owner._record_access(context,'/crm/contact/detail/8'))
                self.assertIn(('GET','crm/permission/list',{'bizType':3,'bizId':'8'}),requests)
                row['userId']=2
                self.assertIn('没有此联系人记录本身的编辑权限',
                              owner._record_access(context,'/crm/contact/detail/8'))
            finally:
                owner.turn_context = SlimTurnContext()
            identity['permissions']=None
            with self.assertRaises(BusinessToolUnavailableError):
                owner._record_access(context,'/crm/customer/detail/7')
            identity['user']['id']=2
            with self.assertRaises(BusinessToolIdentityError):
                owner._record_access(context,'/crm/customer/detail/7')
        # No new application API lookup for a different application page family.
        self.assertEqual('',owner._record_access(context,'/hrm/employee/detail/7'))

# --- test_record_sections.py ---

ROUTER="""path: '/crm', children: [{ path: 'customer/detail/:id',
meta: { activeMenu: '/crm/customer' }, component: () => import('@/views/crm/customer/detail/index.vue') }]"""

class RecordSections(unittest.TestCase):
    def test_literal_component_labels_are_bounded_and_dynamic_comments_are_omitted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);src=root/'src'
            for path,text in ((src/'utils/dict.ts',''),(src/'router/modules/remaining.ts',ROUTER),
                              (src/'views/crm/customer/detail/index.vue','''<template>
<el-tab-pane label="联系人"/><el-tab-pane label="合同" lazy/><el-tab-pane :label="title"/>
<!-- <el-tab-pane label="隐藏注释"/> --><el-tab-pane label="不固定" v-for="t in tabs" />
<el-tab-pane label="合同"/><el-tab-pane label="动态覆盖" :label="title"/></template>''')):
                path.parent.mkdir(parents=True,exist_ok=True);path.write_text(text)
            ui=UiSource.read(root)
            self.assertEqual(ui.record_sections,{'/crm/customer/detail/{id}':('联系人','合同')})
            self.assertEqual(UiSource.none().record_sections,{})
            for enabled in (False,True):
                data=YudaoGoalData(_Client(),DOCS,ui=ui,native_sections=enabled)
                e=data.index().entity('crm/customer')
                self.assertEqual(e.sections,('联系人','合同') if enabled else ())
                self.assertEqual('sections' in data.capabilities(),enabled)

    def test_a_component_outside_views_cannot_supply_tabs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);src=root/'src'
            for path,text in ((src/'utils/dict.ts',''),(src/'router/modules/remaining.ts',ROUTER.replace('crm/customer/detail/index.vue','../uploads/index.vue')),
                              (src/'uploads/index.vue','<el-tab-pane label="秘密"/>')):
                path.parent.mkdir(parents=True,exist_ok=True);path.write_text(text)
            (src/'views').mkdir(exist_ok=True)
            self.assertEqual(UiSource.read(root).record_sections,{})

if __name__=='__main__':unittest.main()
