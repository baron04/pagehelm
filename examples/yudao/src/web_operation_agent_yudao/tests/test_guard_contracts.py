"""Consolidated Yudao guard and scope contracts: guard identity, page load, native scope, and read scope."""

import unittest
from unittest.mock import patch
from web_operation_agent_yudao.host.guard_identity import GuardIdentity
from web_operation_agent_yudao.host.page_guard import GuardRefused
from web_operation_agent_yudao.host.page_guard import GuardRefused, NativePageGuard
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace as NS
import json
from web_operation_agent.execution.action_admission import ActionAdmissionRefused
from web_operation_agent_yudao.executor.model_page_policy import NativePageReview
from web_operation_agent_yudao.host.native_server import YudaoHostConfig
from web_operation_agent_yudao.executor.slim_loop import TOOLS, scoped_page_tools, page_scope_notice, _requirements
from . import test_model_page_policy as policy_fixture
from web_operation_agent.execution.read_summary import SummaryRefused
from web_operation_agent.tests.goal.test_data_read_tools import context
from web_operation_agent_yudao.reads.filter_semantics import FilterSemantics, LABELS
from web_operation_agent_yudao.tests.test_read_summary import knowledge

# --- test_guard_identity.py ---

class GuardIdentityTests(unittest.TestCase):
    def test_cache_binds_tenant_token_and_verified_actor_without_retaining_credentials(self):
        now = [0.0]
        identity = GuardIdentity("http://fixture.test", clock=lambda: now[0], limit=2)
        with patch("web_operation_agent_yudao.host.guard_identity.YudaoClient.for_token") as client:
            client.return_value.get.return_value = {"user": {"id": 7}}
            first = identity("synthetic-private-token", "1")
            self.assertEqual(identity("synthetic-private-token", "1"), first)
            self.assertEqual(client.call_count, 1)
            self.assertNotEqual(identity("synthetic-private-token", "2"), first)
            self.assertEqual(identity("synthetic-new-token", "1"), first)
            self.assertEqual(len(identity._cache), 2)
            now[0] = 61
            identity("synthetic-new-token", "1")
            self.assertEqual(client.call_count, 4)
        self.assertNotIn("synthetic-private-token", str(identity._cache))
        self.assertNotIn("synthetic-new-token", str(identity._cache))

    def test_identity_failures_are_never_cached(self):
        identity = GuardIdentity("http://fixture.test")
        with patch("web_operation_agent_yudao.host.guard_identity.YudaoClient.for_token") as client:
            client.return_value.get.side_effect = RuntimeError("synthetic unavailable")
            for _ in range(2):
                with self.assertRaises(GuardRefused): identity("synthetic", "1")
            self.assertEqual(client.call_count, 2)
            self.assertFalse(identity._cache)


if __name__ == "__main__": unittest.main()

# --- test_guard_page_load.py ---

A, OWNER = "a" * 64, "c" * 64
LISTED = "/admin-api/project/project/{id}"          # a GET the release scan says may write
LOAD = "/admin-api/project/project/17?x=1"
OTHER_WRITING_GET = "/admin-api/project/project/17"


class PageLoadTests(unittest.TestCase):
    def setUp(self):
        self.now = 0.0
        self.guard = NativePageGuard(frozenset(), clock=lambda: self.now, writing_gets=frozenset({LISTED}))
        self.guard.begin(A, OWNER)

    def get(self, target, method="GET"):
        with self.guard.request(A, method, target):
            pass

    def test_a_scan_listed_get_is_refused_without_a_page_opening(self):
        with self.assertRaises(GuardRefused):
            self.get(LOAD)
        self.assertEqual(self.guard.page_loads_since(A), ())

    def test_it_passes_while_the_page_opens_and_is_kept_in_the_private_record(self):
        mark = self.guard.page_load_mark(A)
        self.guard.arm_page_load(A)
        self.get(LOAD)
        self.assertEqual([path for _n, path in self.guard.page_loads_since(A, mark)], ["/admin-api/project/project/17"])

    def test_the_window_for_it_is_short(self):
        self.guard.arm_page_load(A, 5)
        self.now = 6.0
        with self.assertRaises(GuardRefused):
            self.get(LOAD)

    def test_writes_stay_refused_while_the_page_loads(self):
        self.guard.arm_page_load(A)
        for method, target in (("POST", "/admin-api/project/project/create"), ("PUT", "/admin-api/project/project/17"),
                               ("GET", "/admin-api/project/project/%31%37")):
            with self.subTest(method=method), self.assertRaises(GuardRefused):
                self.get(target, method)

    def test_an_ordinary_get_is_not_recorded_as_a_pass(self):
        mark = self.guard.page_load_mark(A)
        self.guard.arm_page_load(A)
        self.get("/admin-api/crm/customer/get?id=1")                 # admitted by the method fence as ever
        self.assertEqual(self.guard.page_loads_since(A, mark), ())

    def test_no_open_window_no_pass(self):
        self.guard.end(A, OWNER)
        self.guard.arm_page_load(A)
        self.get(LOAD)                                               # no window: nothing to pass through
        self.assertEqual(self.guard.page_loads_since(A), ())

    def test_an_unanswered_pass_makes_the_actor_uncertain_like_any_write(self):
        self.guard.arm_page_load(A)
        with self.assertRaises(RuntimeError):
            with self.guard.request(A, "GET", LOAD):
                raise RuntimeError("upstream lost")
        with self.assertRaises(GuardRefused) as refused:
            self.get(LOAD)
        self.assertEqual(refused.exception.code, "prior_request_uncertain")


if __name__ == "__main__":
    unittest.main()

# --- test_native_scope.py ---

class NativeScopeTests(unittest.TestCase):
    def test_disabled_handlers_override_menu_and_exact_grants_and_capabilities(self):
        explicit=policy_fixture.review_document()['handlers']
        original=NativePageReview.load(policy_fixture.tiered_document(handlers=explicit),'synthetic-v2')
        closed=replace(original,disabled_handlers=frozenset({'query','paging','fields','lines'}))
        for route in ('/crm/customer','/system/user'):
            for family in closed.disabled_handlers:
                self.assertFalse(closed.permits(family,route))
        self.assertTrue(closed.permits('navigation','/crm/customer'))
        self.assertTrue(closed.permits('tabs','/system/user'))
        self.assertTrue(closed.permits('form_entry','/crm/customer','新增'))
        self.assertFalse(closed.capabilities&{'facets','paging','fill','lines'})
        self.assertNotEqual(closed.digest,original.digest)
        self.assertTrue(original.permits('query','/crm/customer'))

    def test_explicit_deployment_entries_cannot_restore_disabled_query_or_paging(self):
        from .test_model_page_policy import deployment_review
        closed=replace(deployment_review(),disabled_handlers=frozenset({'query','paging'}))
        entries=[(kind,route) for kind,route,*_ in closed.scopes if kind in closed.disabled_handlers]
        self.assertTrue(entries)
        for kind,route in entries:self.assertFalse(closed.permits(kind,route.replace('{id}','1')))
        self.assertFalse({'facets','paging'}&closed.capabilities)
        self.assertIn('fill',closed.capabilities)

    def test_actual_query_admission_refuses_before_any_native_read(self):
        fixture=policy_fixture.QueryTests();fixture.setUp()
        fixture.policy.page_review=replace(fixture.policy.page_review,disabled_handlers=frozenset({'query'}))
        before=fixture.page(path='/crm/customer',elements=(fixture.input(1),))
        with self.assertRaises(ActionAdmissionRefused):
            fixture.runtime.prepare('fill',{'ref':'e1','value':'any'},before,context=fixture.context,checkpoint=lambda:None)

    def test_tool_contract_omits_disabled_options_without_mutating_default_tools(self):
        original=json.dumps(TOOLS,ensure_ascii=False)
        review=NS(disabled_handlers=frozenset({'query','lines'}))
        offered={s['function']['name']:s for s in scoped_page_tools(review)}
        fields=offered['fill_fields']['function']['parameters']['properties']
        self.assertNotIn('then_click',fields);self.assertNotIn('add_lines',fields)
        self.assertIn('then_highlight',fields);self.assertIn('call_api',offered)
        self.assertIn('页面筛选',page_scope_notice(review))
        closed=NS(disabled_handlers=frozenset({'query','paging','fields','lines'}))
        names={s['function']['name'] for s in scoped_page_tools(closed)}
        self.assertFalse(names&{'input','select','fill_fields'})
        self.assertTrue({'goto','call_api','find_record','highlight'}<=names)
        self.assertFalse(_requirements('goto',{'open':'新增'},None,closed))
        self.assertEqual(json.dumps(TOOLS,ensure_ascii=False),original)

    def test_configuration_is_immutable_and_cli_forwards_repeated_closures(self):
        base=dict(api_base='http://synthetic.invalid',public_origin='http://synthetic.invalid',state_dir=Path('/synthetic/unused'))
        for invalid in (['query'],frozenset({'navigation'}),frozenset({'typo'})):
            with self.assertRaises(ValueError):YudaoHostConfig(**base,native_page_disabled_handlers=invalid)
        from web_operation_agent_yudao.host import native_server as native
        class Composed(Exception):pass
        captured=[]
        def compose(config):captured.append(config);raise Composed()
        with patch.dict(native.os.environ,{'AGENT_OPENAI_API_KEY':'synthetic-unused','AGENT_OPENAI_MODEL':'scripted/no-model'},clear=True),\
             patch('web_operation_agent_yudao.host.deployment_validation.validate_native_deployment'),\
             patch('web_operation_agent.modeling.spend.price_for',return_value={}),\
             patch.object(native,'YudaoHost',side_effect=compose):
            with self.assertRaises(Composed):native.main(['--api-base',base['api_base'],'--public-origin',base['public_origin'],
                '--state-dir',str(base['state_dir']),'--native-page-disable','query','--native-page-disable','paging',
                '--no-native-edit-prefill'])
        self.assertEqual(captured[0].native_page_disabled_handlers,frozenset({'query','paging'}))
        self.assertFalse(captured[0].native_edit_prefill)

class EditModeClosureTests(unittest.TestCase):
    def test_create_must_have_consistent_fresh_mode_and_edit_entry_stays_available(self):
        from web_operation_agent.business.draft_steps import DraftStepAdmission
        from web_operation_agent_yudao.executor.model_page_policy import NativeDraftSteps
        from web_operation_agent.schemas import ElementRef,ActionReceipt
        from web_operation_agent.transport.protocol import _remote_args_echo
        fixture=policy_fixture.QueryTests();fixture.setUp()
        review=replace(fixture.policy.page_review,allow_edit_prefill=False)
        forms=NS(_evidence=NS(mark=lambda:0,since=lambda mark:()))
        port=NativeDraftSteps(fixture.policy.data,forms,review)
        base={'form_scope':'dialog:editor','form_instance':'live','title':'明细第1行·数量','value':'1'}
        def field(extra):return ElementRef('e1','spinbutton','数量','input',1,{**base,**extra})
        for mode in ({},{'form_mode':'update','form_record_id':'7'},{'form_mode':'create','form_record_id':'7'}):
            before=fixture.page(path='/crm/customer',elements=(field(mode),))
            with self.assertRaises(ActionAdmissionRefused):
                DraftStepAdmission(port,'yudao').prepare('fill',{'ref':'e1','value':'2'},before,
                    context=fixture.context,checkpoint=lambda:None)
        shown=field({'form_mode':'create','form_record_id':''})
        before=fixture.page(path='/crm/customer',elements=(shown,))
        admission=DraftStepAdmission(port,'yudao');args={'ref':'e1','value':'2'}
        intent,permit=admission.prepare('fill',args,before,context=fixture.context,checkpoint=lambda:None)
        admission.consume(intent,permit,before,context=fixture.context,checkpoint=lambda:None)
        after=replace(before,epoch=2,elements=[replace(shown,epoch=2,attrs={**shown.attrs,'value':'2'})])
        receipt=ActionReceipt(1,'draft','fill',_remote_args_echo({**args,'epoch':1}),True,observation=after,
            url_before=before.url,url_after=after.url,write_guard_held=True)
        admission.verify(intent,permit,receipt,context=fixture.context,checkpoint=lambda:None)
        changed=replace(after,elements=[replace(after.elements[0],attrs={**shown.attrs,'value':'2','form_mode':'update','form_record_id':'7'})])
        with self.assertRaises(ActionAdmissionRefused):
            admission.verify(intent,permit,replace(receipt,observation=changed),context=fixture.context,checkpoint=lambda:None)
        opener=ElementRef('e1','button','编辑','button',1,{})
        entry=fixture.page(path='/crm/customer',elements=(opener,))
        _,permit=DraftStepAdmission(port,'yudao').prepare('click',{'ref':'e1'},entry,context=fixture.context,checkpoint=lambda:None)
        self.assertEqual(permit.step,'open_entry')

    def test_edit_mode_closure_changes_review_digest_and_model_notice(self):
        review=NativePageReview.load(policy_fixture.review_document(),'synthetic-v1')
        closed=replace(review,allow_edit_prefill=False)
        self.assertNotEqual(review.digest,closed.digest)
        self.assertIn('fill',closed.capabilities)  # reviewed create forms remain offered
        self.assertIn('编辑或模式未知',page_scope_notice(closed))
        with self.assertRaises(ValueError):replace(closed,allow_edit_prefill='false')

# --- test_read_scope.py ---

PERIOD = {"column": "orderDate", "op": "between", "value": ["2026-09-01", "2026-09-30"]}
APPROVED = {"column": "status", "op": "=", "value": 2}
MEASURES = [{"op": "count", "as": "n"}, {"op": "sum", "column": "price", "as": "total"}]


def native(rows, *, semantics=None, equalities=None):
    result = knowledge(rows)
    result._docs["components"]["schemas"]["Order"]["properties"].update({
        "customerId": {"type": "integer"}, "orderDate": {"type": "string", "format": "date"}})
    if semantics is not None:
        result.filter_semantics = FilterSemantics({"/admin-api/orders/page": semantics},
            equalities={"/admin-api/orders/page": equalities} if equalities else None)
    return result


def read(know, spec, **params):
    know.call_api("orders/page", {"pageNo": 1, "pageSize": 2, **params},
        summary=spec, actor_digest=context().principal.actor_authority_digest)
    return know.last_query_answer


class ReadScopeTests(unittest.TestCase):
    def test_ignored_native_customer_filter_is_enforced_across_pages_without_merging_names(self):
        # The existing offline client deliberately ignores native filters.
        know = native([{"id": 1, "name": "同名联系人", "customerId": 7},
                       {"id": 2, "name": "同名联系人", "customerId": 8},
                       {"id": 3, "name": "同名联系人", "customerId": 7}],
                      semantics={"customerId": LABELS["eq"]}, equalities={"customerId": "customerId"})
        result = read(know, {"columns": ["name"]}, customerId="7")
        self.assertTrue(result.complete)
        self.assertEqual((result.source_count, result.matched_count), (3, 2))
        self.assertEqual(result.matched_record_ids, ("1", "3"))
        self.assertEqual(result.rows, (("同名联系人",), ("同名联系人",)))
        self.assertEqual(result.spec.to_json()["where"], [{"column": "customerId", "op": "=", "value": 7}])
        self.assertEqual([c.name for c in result.source_columns], ["name", "customerId"])
        self.assertEqual(len([c for c in know.client.calls if c[0] == "orders/page"]), 2)

    def test_explicit_local_customer_filter_works_without_compiled_native_semantics(self):
        know = native([{"id": 1, "name": "甲", "customerId": 7},
                       {"id": 2, "name": "乙", "customerId": 8}])
        result = read(know, {"columns": ["name"], "where": [
            {"column": "customerId", "op": "=", "value": 7}]})
        self.assertEqual(result.matched_record_ids, ("1",))
        self.assertTrue(result.complete)

    def test_changing_customer_does_not_reuse_the_previous_scope_or_mutate_the_spec(self):
        know = native([{"id": 1, "name": "甲", "customerId": 7},
                       {"id": 2, "name": "乙", "customerId": 8}],
                      semantics={"customerId": LABELS["eq"]}, equalities={"customerId": "customerId"})
        spec = {"columns": ["name"]}
        first = read(know, spec, customerId=7)
        second = read(know, spec, customerId=8)
        self.assertEqual(first.matched_record_ids, ("1",))
        self.assertEqual(second.matched_record_ids, ("2",))
        self.assertEqual(second.spec.to_json()["where"], [{"column": "customerId", "op": "=", "value": 8}])
        self.assertEqual(spec, {"columns": ["name"]})

    def test_empty_customer_result_keeps_exact_native_and_local_predicates(self):
        know = native([], semantics={"customerId": LABELS["eq"]}, equalities={"customerId": "customerId"})
        result = read(know, {"measures": [{"op": "count", "as": "n"}]}, customerId=7)
        scope = {"native_filters": json.loads(result.origin.scope), "computation": result.spec.to_json()}
        self.assertEqual(scope["native_filters"], {"customerId": 7})
        self.assertEqual(scope["computation"]["where"], [{"column": "customerId", "op": "=", "value": 7}])
        self.assertEqual(result.rows, (("0",),))

    def test_missing_relation_value_cannot_certify_an_enforced_customer_subset(self):
        know = native([{"id": 1, "name": "未读到客户关系"}], semantics={"customerId": LABELS["eq"]},
                      equalities={"customerId": "customerId"})
        with self.assertRaises(SummaryRefused) as refused:
            read(know, {"columns": ["name"]}, customerId=7)
        self.assertEqual(refused.exception.code, "missing_column")
        self.assertIsNone(know.last_query_answer)

    def test_unproven_or_non_equality_native_semantics_are_not_guessed(self):
        for semantics in (None, {"customerId": LABELS["in"]}, {"customerId": LABELS["eq"]}):
            know = native([{"id": 1, "name": "甲", "customerId": 7},
                           {"id": 2, "name": "乙", "customerId": 8}], semantics=semantics)
            result = read(know, {"columns": ["name"]}, customerId=7)
            self.assertEqual(result.matched_count, 2)
            self.assertEqual(result.spec.where, ())
            self.assertEqual(json.loads(result.origin.scope), {"customerId": 7})

    def test_native_money_equality_is_not_compared_to_converted_display_money(self):
        # Only identity bindings are reapplied. Native cents must not become a
        # predicate on the summary's converted yuan values.
        know = native([{"id": 1, "price": 100}], semantics={"price": LABELS["eq"]}, equalities={"price": "price"})
        know.money_review = knowledge([], reviewed=True).money_review
        know._docs["paths"]["/admin-api/orders/page"]["get"]["parameters"].append(
            {"name": "price", "in": "query", "schema": {"type": "integer"}})
        result = read(know, {"measures": MEASURES}, price=100)
        self.assertEqual(result.rows, (("1", "1.00"),))
        self.assertEqual(result.spec.where, ())

    def test_period_and_explicit_approval_keep_distinct_populations(self):
        know = native([{"id": 1, "orderDate": "2026-09-04", "status": 0, "price": 100},
                       {"id": 2, "orderDate": "2026-09-15", "status": 2, "price": 200},
                       {"id": 3, "orderDate": "2026-08-10", "status": 2, "price": 400}])
        all_statuses = read(know, {"where": [PERIOD], "measures": MEASURES})
        approved_only = read(know, {"where": [PERIOD, APPROVED], "measures": MEASURES})
        self.assertEqual(all_statuses.rows, (("2", "300"),))
        self.assertEqual(approved_only.rows, (("1", "200"),))
        self.assertEqual(all_statuses.matched_record_ids, ("1", "2"))
        self.assertEqual(approved_only.matched_record_ids, ("2",))
